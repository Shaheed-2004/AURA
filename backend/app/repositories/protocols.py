from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from uuid import UUID

from pydantic import AwareDatetime, TypeAdapter, ValidationError

from app.core.errors import AppError
from app.db.models import ChunkContentType, DocType, ExtractionMethod, MessageRole, SourceStatus

REINDEX_REQUIRED_CODE = "EMBEDDING_REINDEX_REQUIRED"
REINDEX_REQUIRED_MESSAGE = "This source was indexed before embeddings were enabled. Please retry."
DEMO_REINDEX_REQUIRED_MESSAGE = "This demo source needs embeddings from the configured provider."


AuditStatus = Literal["processing", "ready", "failed"]
AUDIT_STALE_TIMEOUT_CODE = "AUDIT_STALE_TIMEOUT"
AUDIT_STALE_TIMEOUT_MESSAGE = (
    "Curriculum audit stalled without progress. Please run it again."
)


@dataclass(frozen=True)
class AuditSummaryRecord:
    id: UUID
    workspace_id: UUID
    syllabus_source_id: UUID
    status: AuditStatus
    topic_count: int
    error_code: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class CurriculumAuditRecord:
    id: UUID
    workspace_id: UUID
    owner_id: str
    syllabus_source_id: UUID
    comparison_source_ids: list[UUID]
    algorithm_version: str
    status: AuditStatus
    result_json: dict[str, Any]
    error_code: str | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime

    def summary(self) -> AuditSummaryRecord:
        return AuditSummaryRecord(
            id=self.id,
            workspace_id=self.workspace_id,
            syllabus_source_id=self.syllabus_source_id,
            status=self.status,
            topic_count=len(self.result_json.get("topics", [])),
            error_code=self.error_code,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


class SourceAbortedError(Exception):
    """A worker lost its ingestion attempt or the source was deleted."""


@dataclass(frozen=True)
class WorkspaceRecord:
    id: UUID
    owner_id: str
    name: str
    is_demo: bool
    source_count: int
    storage_used_bytes: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ConversationRecord:
    id: UUID
    workspace_id: UUID
    owner_id: str
    title: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class MessageRecord:
    id: UUID
    conversation_id: UUID
    workspace_id: UUID
    owner_id: str
    role: MessageRole
    content: str
    citations_json: list[dict[str, Any]]
    retrieval_trace_json: list[dict[str, Any]]
    abstained: bool
    original_question: str | None
    rewritten_question: str | None
    created_at: datetime
    grounding_mode: str = "sources"
    web_citations_json: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class MessagesPageRecord:
    items: list[MessageRecord]
    next_before: str | None


_AWARE_DT = TypeAdapter(AwareDatetime)


def format_message_cursor(created_at: datetime, message_id: UUID) -> str:
    return f"{created_at.astimezone(UTC).isoformat()}|{message_id}"


def parse_message_cursor(before: datetime | str | None) -> tuple[datetime, UUID | None] | None:
    if before is None:
        return None
    if isinstance(before, datetime):
        if before.tzinfo is None or before.utcoffset() is None:
            raise AppError(
                status_code=422,
                code="VALIDATION_ERROR",
                message="Pagination cursor must include a timezone.",
            )
        return before, None
    cleaned = before.strip()
    if not cleaned:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Invalid pagination cursor.",
        )
    if "|" in cleaned:
        parts = cleaned.split("|")
        if len(parts) != 2:
            raise AppError(
                status_code=422,
                code="VALIDATION_ERROR",
                message="Invalid pagination cursor.",
            )
        ts_part, id_part = parts
        try:
            ts = _AWARE_DT.validate_python(ts_part)
            msg_id = UUID(id_part)
        except (ValidationError, ValueError) as exc:
            raise AppError(
                status_code=422,
                code="VALIDATION_ERROR",
                message="Invalid pagination cursor.",
            ) from exc
        return ts, msg_id
    try:
        ts = _AWARE_DT.validate_python(cleaned)
    except ValidationError as exc:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Invalid pagination cursor.",
        ) from exc
    return ts, None


def take_recent_turns_desc(
    rows_desc: Sequence[MessageRecord], max_turns: int
) -> list[MessageRecord]:
    """Group descending messages into turns (assistant terminates a turn) and take last max_turns."""
    if max_turns <= 0 or not rows_desc:
        return []
    turns: list[list[MessageRecord]] = []
    idx = 0
    total = len(rows_desc)
    while idx < total and len(turns) < max_turns:
        msg = rows_desc[idx]
        if msg.role == MessageRole.ASSISTANT:
            turn = [msg]
            if idx + 1 < total and rows_desc[idx + 1].role == MessageRole.USER:
                turn.append(rows_desc[idx + 1])
                idx += 2
            else:
                idx += 1
            turns.append(list(reversed(turn)))
        else:
            turns.append([msg])
            idx += 1
    ordered: list[MessageRecord] = []
    for turn in reversed(turns):
        ordered.extend(turn)
    return ordered


def conversation_title(title: str | None) -> str:
    title = (title or "").strip()
    if len(title) > 120 or "\x00" in title:
        raise AppError(
            status_code=422, code="VALIDATION_ERROR",
            message="Enter a valid conversation title of at most 120 characters.",
        )
    return title or "New conversation"


def conversation_not_found() -> AppError:
    return AppError(
        status_code=404, code="CONVERSATION_NOT_FOUND", message="Conversation was not found."
    )


def require_conversation_workspace(*, exists: bool, is_demo: bool) -> None:
    if is_demo:
        raise AppError(status_code=403, code="DEMO_READ_ONLY", message="Demo workspace is read-only.")
    if not exists:
        raise AppError(status_code=404, code="WORKSPACE_NOT_FOUND", message="Workspace was not found.")


def require_user_message(role: MessageRole | None) -> None:
    if role is None:
        raise AppError(status_code=404, code="MESSAGE_NOT_FOUND", message="Message was not found.")
    if role != MessageRole.USER:
        raise AppError(
            status_code=403, code="ASSISTANT_MESSAGE_PROTECTED",
            message="Assistant messages are retained for citation integrity.",
        )


@dataclass(frozen=True)
class StoredObjectRecord:
    id: UUID
    sha256: str
    object_key: str
    size_bytes: int
    ref_count: int
    state: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class SourceRecord:
    id: UUID
    workspace_id: UUID
    owner_id: str
    stored_object_id: UUID
    filename: str
    doc_type: DocType
    status: SourceStatus
    ingestion_attempt: int
    total_pages: int | None
    processed_pages: int
    size_bytes: int
    object_key: str
    sha256: str
    extraction_summary: dict[str, Any]
    error_code: str | None
    error_message: str | None
    retryable: bool
    created_at: datetime
    updated_at: datetime
    heartbeat_at: datetime


@dataclass(frozen=True)
class ChunkCreate:
    ordinal: int
    text: str
    section_heading: str | None
    content_type: ChunkContentType
    page_start: int
    page_end: int
    page_segments_json: list[dict[str, Any]]
    extraction_method: ExtractionMethod
    content_sha256: str
    embedding: list[float] | None = None


@dataclass(frozen=True)
class ChunkRecord:
    id: UUID
    workspace_id: UUID
    source_id: UUID
    owner_id: str
    ordinal: int
    text: str
    section_heading: str | None
    content_type: ChunkContentType
    page_start: int
    page_end: int
    page_segments_json: list[dict[str, Any]]
    extraction_method: ExtractionMethod
    content_sha256: str
    created_at: datetime
    embedding: list[float] | None = None


@dataclass(frozen=True)
class ChunkCandidate:
    chunk_id: UUID
    source_id: UUID
    source_name: str
    workspace_id: UUID
    owner_id: str
    ordinal: int
    text: str
    section_heading: str | None
    content_type: ChunkContentType
    page_start: int
    page_end: int
    page_segments_json: list[dict[str, Any]]
    extraction_method: ExtractionMethod
    rank: int
    raw_score: float


def filter_ready_source_selection(
    sources: Sequence[tuple[UUID, SourceStatus]], selected_source_ids: Sequence[UUID] | None
) -> list[UUID]:
    statuses = dict(sources)
    selected = dict.fromkeys(selected_source_ids) if selected_source_ids else statuses
    if not selected.keys() <= statuses.keys():
        raise AppError(
            status_code=422,
            code="INVALID_SOURCE_SELECTION",
            message="One or more selected sources are invalid.",
        )
    return [source_id for source_id in selected if statuses[source_id] == SourceStatus.READY]


@dataclass(frozen=True)
class UserQuotaSnapshot:
    active_sources: int
    logical_storage_bytes: int


@dataclass(frozen=True)
class AcquiredObjectResult:
    stored_object: StoredObjectRecord
    already_existed: bool


@dataclass(frozen=True)
class DeletionResult:
    stored_object_id: UUID
    object_key: str
    should_delete_remote: bool


@dataclass(frozen=True)
class DemoSeedSourceSpec:
    source_id: UUID
    filename: str
    doc_type: DocType
    sha256: str
    object_key: str
    size_bytes: int
    total_pages: int
    extraction_summary: dict[str, Any]
    chunks: list[ChunkCreate]


class Phase1Store(Protocol):
    """Owner-scoped repository contract for Phase 1 workspaces, sources, objects, and chunks."""

    # Workspaces
    async def list_owned_workspaces(self, owner_id: str) -> list[WorkspaceRecord]: ...

    async def get_workspace(
        self,
        workspace_id: UUID,
        owner_id: str | None,
        *,
        allow_demo: bool = True,
    ) -> WorkspaceRecord | None: ...

    async def create_workspace(self, owner_id: str, name: str) -> WorkspaceRecord: ...

    async def rename_workspace(
        self, workspace_id: UUID, owner_id: str, name: str
    ) -> WorkspaceRecord | None: ...

    async def delete_workspace(
        self, workspace_id: UUID, owner_id: str
    ) -> list[DeletionResult] | None: ...

    # Conversations and messages
    async def list_curriculum_audits(
        self, workspace_id: UUID, owner_id: str | None, *, allow_demo: bool = True,
    ) -> list[AuditSummaryRecord]: ...

    async def get_curriculum_audit(
        self, workspace_id: UUID, audit_id: UUID, owner_id: str | None, *,
        allow_demo: bool = True,
    ) -> CurriculumAuditRecord | None: ...

    async def create_curriculum_audit(
        self, workspace_id: UUID, owner_id: str, *, syllabus_source_id: UUID,
        comparison_source_ids: Sequence[UUID], algorithm_version: str,
    ) -> CurriculumAuditRecord: ...

    async def update_curriculum_audit(
        self, audit_id: UUID, workspace_id: UUID, owner_id: str, *, status: AuditStatus,
        result_json: dict[str, Any] | None = None, error_code: str | None = None,
        error_message: str | None = None,
    ) -> CurriculumAuditRecord | None: ...

    async def touch_curriculum_audit(
        self, audit_id: UUID, workspace_id: UUID, owner_id: str,
    ) -> bool: ...

    async def reconcile_stale_audits(
        self, stale_before: datetime,
    ) -> list[CurriculumAuditRecord]: ...

    async def seed_demo_audit(
        self, *, audit_id: UUID, workspace_id: UUID, syllabus_source_id: UUID,
        comparison_source_ids: Sequence[UUID], algorithm_version: str,
        result_json: dict[str, Any],
    ) -> None: ...

    async def list_conversations(
        self, workspace_id: UUID, owner_id: str
    ) -> list[ConversationRecord]: ...

    async def create_conversation(
        self, workspace_id: UUID, owner_id: str, title: str | None
    ) -> ConversationRecord: ...

    async def get_conversation(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str
    ) -> ConversationRecord | None: ...

    async def delete_conversation(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str
    ) -> bool: ...

    async def list_messages(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str,
        *, limit: int = 50, before: datetime | str | None = None,
    ) -> MessagesPageRecord: ...

    async def get_recent_history(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str, *, max_turns: int
    ) -> list[MessageRecord]: ...

    async def append_qa_turn(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str, *,
        user_content: str, assistant_content: str, citations_json: list[dict[str, Any]],
        retrieval_trace_json: list[dict[str, Any]], abstained: bool,
        original_question: str, rewritten_question: str,
        new_conversation_title: str | None = None,
        grounding_mode: str = "sources",
        web_citations_json: Sequence[dict[str, Any]] = (),
    ) -> tuple[MessageRecord, MessageRecord]: ...

    async def delete_user_message(
        self, workspace_id: UUID, conversation_id: UUID, message_id: UUID, owner_id: str
    ) -> None: ...

    # Quotas & circuit breakers
    async def get_user_quota_usage(self, owner_id: str) -> UserQuotaSnapshot: ...

    async def get_global_object_storage_bytes(self) -> int: ...

    async def reserve_pdf_transfer(self, month: int, size: int, limit: int) -> bool: ...

    async def get_global_db_usage_bytes(self) -> int: ...

    # Deduplicated stored objects & sources
    async def acquire_or_create_stored_object(
        self,
        *,
        sha256: str,
        size_bytes: int,
        object_key: str,
    ) -> AcquiredObjectResult: ...

    async def mark_stored_object_ready_and_create_source(
        self,
        *,
        stored_object_id: UUID,
        workspace_id: UUID,
        owner_id: str,
        filename: str,
        doc_type: DocType,
    ) -> SourceRecord: ...

    async def create_source_for_existing_object(
        self,
        *,
        stored_object_id: UUID,
        workspace_id: UUID,
        owner_id: str,
        filename: str,
        doc_type: DocType,
    ) -> SourceRecord: ...

    async def rollback_failed_upload(self, stored_object_id: UUID) -> None: ...

    async def release_unused_object_ref(
        self, stored_object_id: UUID
    ) -> DeletionResult | None: ...

    async def delete_stored_object_row(self, stored_object_id: UUID) -> None: ...

    async def get_stored_object(self, stored_object_id: UUID) -> StoredObjectRecord | None: ...

    async def list_sources(
        self,
        workspace_id: UUID,
        owner_id: str | None,
        *,
        allow_demo: bool = True,
    ) -> list[SourceRecord]: ...

    async def get_source(
        self,
        workspace_id: UUID,
        source_id: UUID,
        owner_id: str | None,
        *,
        allow_demo: bool = True,
    ) -> SourceRecord | None: ...

    async def get_source_by_id(self, source_id: UUID) -> SourceRecord | None: ...

    async def update_source_progress(
        self,
        source_id: UUID,
        *,
        expected_attempt: int,
        status: SourceStatus | None = None,
        expected_status: SourceStatus | None = None,
        total_pages: int | None = None,
        processed_pages: int | None = None,
        extraction_summary: dict[str, Any] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        clear_error: bool = False,
        retryable: bool | None = None,
        touch_heartbeat: bool = True,
        start_new_attempt: bool = False,
    ) -> SourceRecord: ...

    async def reset_source_for_retry(
        self,
        workspace_id: UUID,
        source_id: UUID,
        owner_id: str,
    ) -> SourceRecord | None: ...

    async def replace_source_chunks(
        self,
        source_id: UUID,
        workspace_id: UUID,
        owner_id: str,
        chunks: list[ChunkCreate],
        *,
        expected_attempt: int,
        expected_status: SourceStatus | None = None,
    ) -> list[ChunkRecord]: ...

    async def delete_source_chunks(
        self, source_id: UUID, workspace_id: UUID, owner_id: str, *,
        expected_attempt: int, expected_status: SourceStatus,
    ) -> None: ...

    async def list_source_chunks(
        self,
        workspace_id: UUID,
        source_id: UUID,
        owner_id: str | None,
        *,
        allow_demo: bool = True,
    ) -> list[ChunkRecord]: ...

    async def list_chunks_for_indexing(
        self, source_id: UUID, workspace_id: UUID, owner_id: str
    ) -> list[ChunkRecord]: ...

    async def update_chunk_embeddings(
        self, source_id: UUID, workspace_id: UUID, owner_id: str,
        embeddings: list[tuple[UUID, list[float]]], *, expected_attempt: int,
    ) -> int: ...

    async def count_unembedded_chunks(
        self, source_id: UUID, workspace_id: UUID, owner_id: str
    ) -> int: ...

    async def resolve_ready_source_ids(
        self,
        workspace_id: UUID,
        owner_id: str | None,
        selected_source_ids: Sequence[UUID] | None,
        *,
        allow_demo: bool = True,
    ) -> list[UUID]: ...

    async def search_dense_chunks(
        self,
        workspace_id: UUID,
        owner_id: str | None,
        query_embedding: list[float],
        *,
        source_ids: Sequence[UUID],
        limit: int,
        allow_demo: bool = True,
    ) -> list[ChunkCandidate]: ...

    async def search_lexical_chunks(
        self,
        workspace_id: UUID,
        owner_id: str | None,
        query_text: str,
        *,
        source_ids: Sequence[UUID],
        limit: int,
        allow_demo: bool = True,
    ) -> list[ChunkCandidate]: ...

    async def mark_source_deleting(
        self,
        workspace_id: UUID,
        source_id: UUID,
        owner_id: str,
    ) -> SourceRecord | None: ...

    async def finalize_source_deletion(self, source_id: UUID) -> DeletionResult | None: ...

    async def reconcile_stale_sources(
        self,
        stale_before: datetime,
    ) -> list[SourceRecord]: ...

    async def reconcile_interrupted_on_startup(
        self,
    ) -> tuple[list[SourceRecord], list[UUID]]: ...

    async def list_deleting_source_ids(self) -> list[UUID]: ...

    async def reconcile_orphaned_stored_objects(self) -> list[DeletionResult]: ...

    async def seed_demo_workspace(
        self,
        *,
        workspace_id: UUID,
        workspace_name: str,
        sources: list[DemoSeedSourceSpec],
    ) -> WorkspaceRecord: ...
