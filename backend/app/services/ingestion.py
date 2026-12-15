from __future__ import annotations

import asyncio
import hashlib
import io
import logging
from pathlib import PurePosixPath
from typing import Protocol
from uuid import UUID

from fastapi import BackgroundTasks, UploadFile

from app.core.config import Settings
from app.core.errors import AppError
from app.db.models import DocType, SourceStatus
from app.documents.chunker import chunk_extracted_pages
from app.documents.ocr import OcrEngine
from app.documents.pdf_extractor import (
    OCR_PAGE_LIMIT_RECOVERY_MESSAGE,
    InvalidPdfError,
    OcrPageLimitExceededError,
    PdfPageLimitExceededError,
    extract_pdf_pages,
    preflight_pdf_bytes,
    run_in_pymupdf_thread,
)
from app.embeddings.protocol import EmbeddingProviderError
from app.repositories.protocols import Phase1Store, SourceAbortedError, SourceRecord
from app.storage.budget import reserve_pdf_read
from app.storage.protocol import ObjectStorage

logger = logging.getLogger("aura.ingestion")

_STREAM_CHUNK_BYTES = 64 * 1024
_ALLOWED_PDF_MIME_TYPES = frozenset({"", "application/pdf", "application/x-pdf", "application/octet-stream"})


class ChunkIndexer(Protocol):
    """Indexes persisted chunks before ingestion marks a source ready."""

    async def index_source(self, source_id: UUID, *, expected_attempt: int) -> None: ...


def _sanitize_upload_filename(raw_name: str | None) -> str:
    if not raw_name:
        return ""
    # Strip any Windows or POSIX directory components safely
    normalized = raw_name.replace("\\", "/")
    return PurePosixPath(normalized).name.strip()


class IngestionService:
    """Coordinates upload validation, quotas, dedup, PyMuPDF/OCR extraction, and deletion."""

    def __init__(
        self,
        *,
        store: Phase1Store,
        object_storage: ObjectStorage,
        settings: Settings,
        ocr_engine: OcrEngine,
        ocr_semaphore: asyncio.Semaphore,
        chunk_indexer: ChunkIndexer,
    ) -> None:
        self._store = store
        self._object_storage = object_storage
        self._settings = settings
        self._ocr_engine = ocr_engine
        self._ocr_semaphore = ocr_semaphore
        self._chunk_indexer: ChunkIndexer = chunk_indexer

    async def upload_source(
        self,
        *,
        workspace_id: UUID,
        owner_id: str,
        upload_file: UploadFile,
        doc_type: DocType,
        background_tasks: BackgroundTasks,
    ) -> SourceRecord:
        workspace = await self._store.get_workspace(
            workspace_id, owner_id, allow_demo=True
        )
        if workspace is None:
            raise AppError(
                status_code=404,
                code="WORKSPACE_NOT_FOUND",
                message="Workspace was not found.",
            )
        if workspace.is_demo:
            raise AppError(
                status_code=403,
                code="DEMO_READ_ONLY",
                message="Demo workspace is read-only; uploads are forbidden.",
            )

        safe_filename = _sanitize_upload_filename(upload_file.filename)
        if not safe_filename or not safe_filename.lower().endswith(".pdf"):
            raise AppError(
                status_code=422,
                code="INVALID_FILE_TYPE",
                message="Only PDF files (.pdf) are supported.",
            )

        mime_type = (upload_file.content_type or "").split(";", 1)[0].strip().lower()
        if mime_type not in _ALLOWED_PDF_MIME_TYPES:
            raise AppError(
                status_code=422,
                code="INVALID_FILE_TYPE",
                message="Uploaded file content type must be application/pdf.",
            )

        # Stream into a bounded in-memory buffer while hashing incrementally (no local disk writes)
        max_upload_bytes = self._settings.max_upload_mb * 1024 * 1024
        hasher = hashlib.sha256()
        buffer = io.BytesIO()
        total_bytes = 0

        try:
            while True:
                chunk = await upload_file.read(_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_upload_bytes:
                    raise AppError(
                        status_code=413,
                        code="FILE_TOO_LARGE",
                        message=f"Uploaded PDF exceeds the {self._settings.max_upload_mb} MB limit.",
                    )
                hasher.update(chunk)
                buffer.write(chunk)
        finally:
            await upload_file.close()

        if total_bytes == 0:
            raise AppError(
                status_code=422,
                code="INVALID_FILE_TYPE",
                message="Uploaded PDF file is empty.",
            )

        pdf_bytes = buffer.getvalue()
        sha256 = hasher.hexdigest()

        try:
            await run_in_pymupdf_thread(
                preflight_pdf_bytes,
                pdf_bytes,
                max_pages=self._settings.max_pdf_pages,
            )
        except InvalidPdfError as exc:
            raise AppError(
                status_code=422,
                code="INVALID_PDF",
                message=str(exc),
            ) from exc
        except PdfPageLimitExceededError as exc:
            raise AppError(
                status_code=413,
                code="PDF_PAGE_LIMIT_EXCEEDED",
                message=(
                    f"PDF has {exc.page_count} pages, exceeding the "
                    f"{exc.max_pages}-page maximum."
                ),
            ) from exc

        # Enforce per-user logical source & storage quotas across ALL owned workspaces
        quota = await self._store.get_user_quota_usage(owner_id)
        if quota.active_sources >= self._settings.max_user_sources:
            raise AppError(
                status_code=422,
                code="USER_SOURCE_QUOTA_EXCEEDED",
                message=(
                    f"Account limit of {self._settings.max_user_sources} active sources reached."
                ),
            )
        max_user_storage_bytes = self._settings.max_user_storage_mb * 1024 * 1024
        if quota.logical_storage_bytes + total_bytes > max_user_storage_bytes:
            raise AppError(
                status_code=422,
                code="USER_STORAGE_QUOTA_EXCEEDED",
                message=(
                    f"Upload exceeds the {self._settings.max_user_storage_mb} MB "
                    "per-user logical storage quota."
                ),
            )

        # Enforce global DB circuit breaker
        max_global_db_bytes = self._settings.max_global_db_usage_mb * 1024 * 1024
        if await self._store.get_global_db_usage_bytes() >= max_global_db_bytes:
            raise AppError(
                status_code=503,
                code="GLOBAL_DB_LIMIT_REACHED",
                message="Database capacity threshold reached. Please try again later.",
                retryable=True,
            )

        object_key = f"objects/{sha256[:2]}/{sha256}.pdf"
        acquired = await self._store.acquire_or_create_stored_object(
            sha256=sha256,
            size_bytes=total_bytes,
            object_key=object_key,
        )

        if not acquired.already_existed:
            max_global_object_bytes = (
                self._settings.max_global_object_storage_mb * 1024 * 1024
            )
            if await self._store.get_global_object_storage_bytes() > max_global_object_bytes:
                await self._store.rollback_failed_upload(acquired.stored_object.id)
                raise AppError(
                    status_code=503,
                    code="GLOBAL_STORAGE_LIMIT_REACHED",
                    message="Object storage capacity threshold reached. Please try again later.",
                    retryable=True,
                )

            put_succeeded = False
            try:
                await self._object_storage.put_object(
                    object_key,
                    pdf_bytes,
                    content_type="application/pdf",
                )
                put_succeeded = True
                source = await self._store.mark_stored_object_ready_and_create_source(
                    stored_object_id=acquired.stored_object.id,
                    workspace_id=workspace_id,
                    owner_id=owner_id,
                    filename=safe_filename,
                    doc_type=doc_type,
                )
            except Exception:
                if put_succeeded:
                    try:
                        await self._object_storage.delete_object(object_key)
                    except Exception:
                        logger.exception(
                            "Failed compensating remote delete for object %s", acquired.stored_object.id
                        )
                await self._store.rollback_failed_upload(acquired.stored_object.id)
                raise
        else:
            try:
                source = await self._store.create_source_for_existing_object(
                    stored_object_id=acquired.stored_object.id,
                    workspace_id=workspace_id,
                    owner_id=owner_id,
                    filename=safe_filename,
                    doc_type=doc_type,
                )
            except Exception:
                del_res = await self._store.release_unused_object_ref(
                    acquired.stored_object.id
                )
                if del_res is not None and del_res.should_delete_remote:
                    try:
                        await self._object_storage.delete_object(del_res.object_key)
                        await self._store.delete_stored_object_row(del_res.stored_object_id)
                    except Exception:
                        logger.exception(
                            "Failed compensating ref release for object %s",
                            del_res.stored_object_id,
                        )
                raise

        # Note: FastAPI BackgroundTasks are in-process and not a durable job queue.
        # Reliability is provided by idempotent chunk writes, heartbeat updates,
        # the stale-job watchdog, and startup reconciliation.
        background_tasks.add_task(
            self.process_source_ingestion, source.id, expected_attempt=source.ingestion_attempt
        )
        return source

    async def process_source_ingestion(self, source_id: UUID, *, expected_attempt: int) -> None:
        try:
            await self._process_source_ingestion(source_id, expected_attempt)
        except SourceAbortedError:
            return

    async def _process_source_ingestion(self, source_id: UUID, expected_attempt: int) -> None:
        stage = SourceStatus.PARSING
        source = await self._store.update_source_progress(
            source_id,
            expected_attempt=expected_attempt,
            expected_status=SourceStatus.PENDING,
            status=stage,
            clear_error=True,
            retryable=False,
        )
        scope = (source_id, source.workspace_id, source.owner_id)

        try:
            await reserve_pdf_read(self._store, self._settings, source.size_bytes)
            stream = await self._object_storage.get_object_range(source.object_key)
            buf = bytearray()
            async for chunk in stream.body:
                buf.extend(chunk)
            pdf_bytes = bytes(buf)

            async def _on_page_done(
                processed: int, total: int, embedded: int, ocr: int
            ) -> None:
                await self._store.update_source_progress(
                    source_id,
                    expected_attempt=expected_attempt,
                    expected_status=SourceStatus.PARSING,
                    total_pages=total,
                    processed_pages=processed,
                    extraction_summary={"embedded_pages": embedded, "ocr_pages": ocr},
                )

            extracted = await extract_pdf_pages(
                pdf_bytes,
                settings=self._settings,
                ocr_engine=self._ocr_engine,
                ocr_semaphore=self._ocr_semaphore,
                on_page_done=_on_page_done,
            )
            await self._store.replace_source_chunks(
                *scope,
                chunks=chunk_extracted_pages(extracted.pages),
                expected_attempt=expected_attempt,
                expected_status=stage,
            )
            await self._store.update_source_progress(
                source_id,
                expected_attempt=expected_attempt,
                expected_status=stage,
                status=SourceStatus.INDEXING,
                total_pages=extracted.total_pages,
                processed_pages=extracted.total_pages,
                extraction_summary={
                    "embedded_pages": extracted.embedded_pages,
                    "ocr_pages": extracted.ocr_pages,
                },
            )
            stage = SourceStatus.INDEXING
            await self._chunk_indexer.index_source(source_id, expected_attempt=expected_attempt)
            if await self._store.count_unembedded_chunks(*scope):
                raise EmbeddingProviderError("Some chunks are missing valid embeddings.")
            await self._store.update_source_progress(
                source_id,
                expected_attempt=expected_attempt,
                expected_status=stage,
                status=SourceStatus.READY,
                clear_error=True,
                retryable=False,
                touch_heartbeat=False,
            )
            return
        except SourceAbortedError:
            raise
        except AppError as exc:
            code = exc.code
            message = exc.message
            retryable = exc.retryable
        except EmbeddingProviderError as exc:
            code = "EMBEDDING_PROVIDER_FAILED"
            message = "Document indexing failed while generating embeddings."
            retryable = exc.retryable
        except (InvalidPdfError, PdfPageLimitExceededError, OcrPageLimitExceededError) as exc:
            await self._store.delete_source_chunks(
                *scope, expected_attempt=expected_attempt, expected_status=stage
            )
            if isinstance(exc, OcrPageLimitExceededError):
                code = "OCR_PAGE_LIMIT_EXCEEDED"
                message = OCR_PAGE_LIMIT_RECOVERY_MESSAGE
            else:
                code = (
                    "PDF_PAGE_LIMIT_EXCEEDED"
                    if isinstance(exc, PdfPageLimitExceededError)
                    else "INVALID_PDF"
                )
                message = str(exc)
            retryable = False
        except Exception:
            await self._store.update_source_progress(
                source_id,
                expected_attempt=expected_attempt,
                expected_status=stage,
                status=SourceStatus.FAILED,
                error_code="INGESTION_FAILED",
                error_message="Document processing failed due to a temporary error. Please retry.",
                retryable=True,
                touch_heartbeat=False,
            )
            logger.exception("Ingestion failed for source_id=%s", source_id)
            return

        await self._store.update_source_progress(
            source_id,
            expected_attempt=expected_attempt,
            expected_status=stage,
            status=SourceStatus.FAILED,
            error_code=code,
            error_message=message,
            retryable=retryable,
            touch_heartbeat=False,
        )

    async def retry_source(
        self,
        *,
        workspace_id: UUID,
        source_id: UUID,
        owner_id: str,
        background_tasks: BackgroundTasks,
    ) -> SourceRecord:
        workspace = await self._store.get_workspace(
            workspace_id, owner_id, allow_demo=True
        )
        if workspace is None:
            raise AppError(
                status_code=404,
                code="WORKSPACE_NOT_FOUND",
                message="Workspace was not found.",
            )
        if workspace.is_demo:
            raise AppError(
                status_code=403,
                code="DEMO_READ_ONLY",
                message="Demo workspace is read-only.",
            )
        source = await self._store.reset_source_for_retry(
            workspace_id, source_id, owner_id
        )
        if source is None:
            raise AppError(
                status_code=404,
                code="SOURCE_NOT_FOUND",
                message="Source was not found.",
            )
        background_tasks.add_task(
            self.process_source_ingestion, source.id, expected_attempt=source.ingestion_attempt
        )
        return source

    async def request_delete_source(
        self,
        *,
        workspace_id: UUID,
        source_id: UUID,
        owner_id: str,
        background_tasks: BackgroundTasks,
    ) -> SourceRecord:
        workspace = await self._store.get_workspace(
            workspace_id, owner_id, allow_demo=True
        )
        if workspace is None:
            raise AppError(
                status_code=404,
                code="WORKSPACE_NOT_FOUND",
                message="Workspace was not found.",
            )
        if workspace.is_demo:
            raise AppError(
                status_code=403,
                code="DEMO_READ_ONLY",
                message="Demo workspace is read-only.",
            )
        source = await self._store.mark_source_deleting(
            workspace_id, source_id, owner_id
        )
        if source is None:
            raise AppError(
                status_code=404,
                code="SOURCE_NOT_FOUND",
                message="Source was not found.",
            )
        background_tasks.add_task(self.finalize_source_deletion_task, source.id)
        return source

    async def finalize_source_deletion_task(self, source_id: UUID) -> None:
        result = await self._store.finalize_source_deletion(source_id)
        if result is not None and result.should_delete_remote:
            await self._object_storage.delete_object(result.object_key)
            await self._store.delete_stored_object_row(result.stored_object_id)

    async def delete_workspace(self, *, workspace_id: UUID, owner_id: str) -> None:
        workspace = await self._store.get_workspace(
            workspace_id, owner_id, allow_demo=True
        )
        if workspace is None:
            raise AppError(
                status_code=404,
                code="WORKSPACE_NOT_FOUND",
                message="Workspace was not found.",
            )
        if workspace.is_demo:
            raise AppError(
                status_code=403,
                code="DEMO_READ_ONLY",
                message="Demo workspace deletion is forbidden.",
            )
        deletions = await self._store.delete_workspace(workspace_id, owner_id)
        if deletions is None:
            raise AppError(
                status_code=404,
                code="WORKSPACE_NOT_FOUND",
                message="Workspace was not found.",
            )
        for result in deletions:
            if result.should_delete_remote:
                await self._object_storage.delete_object(result.object_key)
                await self._store.delete_stored_object_row(result.stored_object_id)
