from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.api.dependencies import (
    enforce_upload_rate_limit,
    enforce_user_rate_limit,
    enforce_workspace_read_rate_limit,
    ensure_demo_seeded,
    get_app_settings,
    get_ingestion_service,
    get_object_storage,
    get_phase1_store,
)
from app.core.auth import AuthenticatedUser
from app.core.config import Settings
from app.core.errors import AppError
from app.db.models import DocType, SourceStatus
from app.repositories.protocols import Phase1Store, SourceRecord
from app.services.ingestion import IngestionService
from app.storage.budget import reserve_pdf_read
from app.storage.protocol import ObjectStorage

router = APIRouter(prefix="/workspaces/{workspace_id}/sources", tags=["sources"])

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class ExtractionSummaryResponse(BaseModel):
    embedded_pages: int = 0
    ocr_pages: int = 0


class SourceResponse(BaseModel):
    id: str
    workspace_id: str
    filename: str
    doc_type: DocType
    status: SourceStatus
    total_pages: int | None
    processed_pages: int
    size_bytes: int
    extraction_summary: ExtractionSummaryResponse
    error_code: str | None
    error_message: str | None
    retryable: bool
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_record(cls, rec: SourceRecord) -> SourceResponse:
        summary = rec.extraction_summary or {}
        return cls(
            id=str(rec.id),
            workspace_id=str(rec.workspace_id),
            filename=rec.filename,
            doc_type=rec.doc_type,
            status=rec.status,
            total_pages=rec.total_pages,
            processed_pages=rec.processed_pages,
            size_bytes=rec.size_bytes,
            extraction_summary=ExtractionSummaryResponse(
                embedded_pages=int(summary.get("embedded_pages", 0)),
                ocr_pages=int(summary.get("ocr_pages", 0)),
            ),
            error_code=rec.error_code,
            error_message=rec.error_message,
            retryable=rec.retryable,
            created_at=rec.created_at,
            updated_at=rec.updated_at,
        )


class SourceListResponse(BaseModel):
    items: list[SourceResponse]


class SourceDeleteAcceptedResponse(BaseModel):
    id: str
    status: Literal["deleting"] = "deleting"


def _sanitize_disposition_filename(filename: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", filename).strip("._")
    if not cleaned:
        return "document.pdf"
    if not cleaned.lower().endswith(".pdf"):
        return f"{cleaned}.pdf"
    return cleaned


def _etag_matches(if_none_match: str | None, expected_etag: str) -> bool:
    if not if_none_match:
        return False
    expected_unquoted = expected_etag.strip().strip('"')
    for candidate in if_none_match.split(","):
        token = candidate.strip()
        if not token:
            continue
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        if token.strip('"') == expected_unquoted:
            return True
    return False


def _parse_single_byte_range(range_header: str, total_size: int) -> tuple[int, int] | None:
    if total_size <= 0:
        return None
    raw = range_header.strip()
    if len(raw) > 128 or not raw.isascii() or not raw.lower().startswith("bytes="):
        return None
    spec = raw[len("bytes=") :].strip()
    if not spec or "," in spec or "-" not in spec:
        return None
    start_str, end_str = spec.split("-", 1)
    start_str = start_str.strip()
    end_str = end_str.strip()

    if not start_str and not end_str:
        return None

    if not start_str:
        if not end_str.isdigit():
            return None
        suffix_len = int(end_str)
        if suffix_len <= 0:
            return None
        start = max(0, total_size - suffix_len)
        end = total_size - 1
        return start, end

    if not start_str.isdigit():
        return None
    start = int(start_str)
    if start >= total_size:
        return None

    if not end_str:
        end = total_size - 1
    else:
        if not end_str.isdigit():
            return None
        end = int(end_str)
        if end < start:
            return None
        end = min(end, total_size - 1)

    return start, end


@router.post(
    "",
    response_model=SourceResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(ensure_demo_seeded)],
)
async def upload_source(
    workspace_id: UUID,
    background_tasks: BackgroundTasks,
    user: Annotated[AuthenticatedUser, Depends(enforce_upload_rate_limit)],
    ingestion_service: Annotated[IngestionService, Depends(get_ingestion_service)],
    file: Annotated[UploadFile, File(...)],
    doc_type: Annotated[DocType, Form()] = DocType.OTHER,
) -> SourceResponse:
    source = await ingestion_service.upload_source(
        workspace_id=workspace_id,
        owner_id=user.owner_id,
        upload_file=file,
        doc_type=doc_type,
        background_tasks=background_tasks,
    )
    return SourceResponse.from_record(source)


@router.get(
    "",
    response_model=SourceListResponse,
    dependencies=[Depends(ensure_demo_seeded)],
)
async def list_sources(
    workspace_id: UUID,
    user: Annotated[AuthenticatedUser | None, Depends(enforce_workspace_read_rate_limit)],
    store: Annotated[Phase1Store, Depends(get_phase1_store)],
) -> SourceListResponse:
    owner_id = user.owner_id if user is not None else None
    ws = await store.get_workspace(workspace_id, owner_id, allow_demo=True)
    if ws is None:
        raise AppError(
            status_code=404,
            code="WORKSPACE_NOT_FOUND",
            message="Workspace was not found.",
        )
    sources = await store.list_sources(workspace_id, owner_id, allow_demo=True)
    return SourceListResponse(items=[SourceResponse.from_record(s) for s in sources])


@router.get(
    "/{source_id}",
    response_model=SourceResponse,
    dependencies=[Depends(ensure_demo_seeded)],
)
async def get_source(
    workspace_id: UUID,
    source_id: UUID,
    user: Annotated[AuthenticatedUser | None, Depends(enforce_workspace_read_rate_limit)],
    store: Annotated[Phase1Store, Depends(get_phase1_store)],
) -> SourceResponse:
    owner_id = user.owner_id if user is not None else None
    source = await store.get_source(workspace_id, source_id, owner_id, allow_demo=True)
    if source is None:
        raise AppError(
            status_code=404,
            code="SOURCE_NOT_FOUND",
            message="Source was not found.",
        )
    return SourceResponse.from_record(source)


@router.post(
    "/{source_id}/retry",
    response_model=SourceResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(ensure_demo_seeded)],
)
async def retry_source(
    workspace_id: UUID,
    source_id: UUID,
    background_tasks: BackgroundTasks,
    user: Annotated[AuthenticatedUser, Depends(enforce_user_rate_limit)],
    ingestion_service: Annotated[IngestionService, Depends(get_ingestion_service)],
) -> SourceResponse:
    source = await ingestion_service.retry_source(
        workspace_id=workspace_id,
        source_id=source_id,
        owner_id=user.owner_id,
        background_tasks=background_tasks,
    )
    return SourceResponse.from_record(source)


@router.delete(
    "/{source_id}",
    response_model=SourceDeleteAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(ensure_demo_seeded)],
)
async def delete_source(
    workspace_id: UUID,
    source_id: UUID,
    background_tasks: BackgroundTasks,
    user: Annotated[AuthenticatedUser, Depends(enforce_user_rate_limit)],
    ingestion_service: Annotated[IngestionService, Depends(get_ingestion_service)],
) -> SourceDeleteAcceptedResponse:
    source = await ingestion_service.request_delete_source(
        workspace_id=workspace_id,
        source_id=source_id,
        owner_id=user.owner_id,
        background_tasks=background_tasks,
    )
    return SourceDeleteAcceptedResponse(id=str(source.id), status="deleting")


@router.get(
    "/{source_id}/file",
    dependencies=[Depends(ensure_demo_seeded)],
)
async def stream_source_file(
    request: Request,
    workspace_id: UUID,
    source_id: UUID,
    user: Annotated[AuthenticatedUser | None, Depends(enforce_workspace_read_rate_limit)],
    store: Annotated[Phase1Store, Depends(get_phase1_store)],
    object_storage: Annotated[ObjectStorage, Depends(get_object_storage)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> Response:
    owner_id = user.owner_id if user is not None else None
    source = await store.get_source(workspace_id, source_id, owner_id, allow_demo=True)
    if source is None or source.status == SourceStatus.DELETING:
        raise AppError(
            status_code=404,
            code="SOURCE_NOT_FOUND",
            message="Source was not found.",
        )

    etag = f'"sha256-{source.sha256}"'
    safe_name = _sanitize_disposition_filename(source.filename)
    base_headers = {
        "Accept-Ranges": "bytes",
        "ETag": etag,
        "Vary": "Authorization",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": f"private, max-age={settings.pdf_cache_max_age_seconds}",
        "Content-Disposition": f'inline; filename="{safe_name}"',
    }

    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=base_headers)

    total = source.size_bytes
    range_header = request.headers.get("range")
    if range_header is not None:
        parsed_range = _parse_single_byte_range(range_header, total)
        if parsed_range is None:
            raise AppError(
                status_code=416,
                code="RANGE_NOT_SATISFIABLE",
                message="Requested byte range is not satisfiable.",
                headers={
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes */{total}",
                },
            )
        start, end = parsed_range
        await reserve_pdf_read(store, settings, end - start + 1)
        stream = await object_storage.get_object_range(
            source.object_key, start=start, end=end
        )
        return StreamingResponse(
            stream.body,
            status_code=status.HTTP_206_PARTIAL_CONTENT,
            media_type="application/pdf",
            headers={
                **base_headers,
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(end - start + 1),
            },
        )

    await reserve_pdf_read(store, settings, total)
    stream = await object_storage.get_object_range(source.object_key)
    return StreamingResponse(
        stream.body,
        status_code=status.HTTP_200_OK,
        media_type="application/pdf",
        headers={
            **base_headers,
            "Content-Length": str(total),
        },
    )
