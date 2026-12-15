from __future__ import annotations

import asyncio
import time
import uuid
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from typing import cast as cast_status
from uuid import UUID

from sqlalchemy import (
    Select,
    and_,
    cast,
    column,
    delete,
    func,
    literal_column,
    or_,
    select,
    text,
    tuple_,
    update,
    values,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import RESERVED_DEMO_OWNER_ID, SCHEMA_EMBEDDING_DIMENSIONS
from app.core.errors import AppError
from app.db.models import (
    Chunk,
    Conversation,
    CurriculumAudit,
    DocType,
    Message,
    MessageRole,
    PdfTransferUsage,
    SourceDocument,
    SourceStatus,
    StoredObject,
    Workspace,
)
from app.repositories.protocols import (
    AUDIT_STALE_TIMEOUT_CODE,
    AUDIT_STALE_TIMEOUT_MESSAGE,
    DEMO_REINDEX_REQUIRED_MESSAGE,
    REINDEX_REQUIRED_CODE,
    REINDEX_REQUIRED_MESSAGE,
    AcquiredObjectResult,
    AuditStatus,
    AuditSummaryRecord,
    ChunkCandidate,
    ChunkCreate,
    ChunkRecord,
    ConversationRecord,
    CurriculumAuditRecord,
    DeletionResult,
    DemoSeedSourceSpec,
    MessageRecord,
    MessagesPageRecord,
    SourceAbortedError,
    SourceRecord,
    StoredObjectRecord,
    UserQuotaSnapshot,
    WorkspaceRecord,
    conversation_not_found,
    conversation_title,
    filter_ready_source_selection,
    format_message_cursor,
    parse_message_cursor,
    require_conversation_workspace,
    require_user_message,
    take_recent_turns_desc,
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _digest_lock_key(sha256: str) -> int:
    # Signed 63-bit positive integer derived from the first 15 hex chars of sha256
    return int(sha256[:15], 16)


class PostgresPhase1Store:
    """Async SQLAlchemy 2.0 implementation of Phase1Store for Neon Postgres."""

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], *,
        max_user_sources: int = 10, max_user_bytes: int = 100 * 1024**2,
    ) -> None:
        self._max_user_sources = max_user_sources
        self._max_user_bytes = max_user_bytes
        self._session_factory = session_factory

    @staticmethod
    def _to_object_record(obj: StoredObject) -> StoredObjectRecord:
        return StoredObjectRecord(
            id=obj.id,
            sha256=obj.sha256,
            object_key=obj.object_key,
            size_bytes=obj.size_bytes,
            ref_count=obj.ref_count,
            state=obj.state,
            created_at=obj.created_at,
            updated_at=obj.updated_at,
        )

    @staticmethod
    def _to_source_record(src: SourceDocument, obj: StoredObject) -> SourceRecord:
        return SourceRecord(
            id=src.id,
            workspace_id=src.workspace_id,
            owner_id=src.owner_id,
            stored_object_id=src.stored_object_id,
            filename=src.filename,
            doc_type=src.doc_type,
            status=src.status,
            ingestion_attempt=src.ingestion_attempt,
            total_pages=src.total_pages,
            processed_pages=src.processed_pages,
            size_bytes=obj.size_bytes,
            object_key=obj.object_key,
            sha256=obj.sha256,
            extraction_summary=dict(src.extraction_summary or {}),
            error_code=src.error_code,
            error_message=src.error_message,
            retryable=src.retryable,
            created_at=src.created_at,
            updated_at=src.updated_at,
            heartbeat_at=src.heartbeat_at,
        )

    @staticmethod
    def _to_chunk_record(chunk: Chunk) -> ChunkRecord:
        return ChunkRecord(
            id=chunk.id,
            workspace_id=chunk.workspace_id,
            source_id=chunk.source_id,
            owner_id=chunk.owner_id,
            ordinal=chunk.ordinal,
            text=chunk.text,
            section_heading=chunk.section_heading,
            content_type=chunk.content_type,
            page_start=chunk.page_start,
            page_end=chunk.page_end,
            page_segments_json=list(chunk.page_segments_json),
            extraction_method=chunk.extraction_method,
            content_sha256=chunk.content_sha256,
            created_at=chunk.created_at,
            embedding=list(map(float, chunk.embedding)) if chunk.embedding is not None else None,
        )

    async def _workspace_stats(
        self, session: AsyncSession, workspace_id: UUID
    ) -> tuple[int, int]:
        stmt = (
            select(
                func.count(SourceDocument.id),
                func.coalesce(func.sum(StoredObject.size_bytes), 0),
            )
            .select_from(SourceDocument)
            .join(StoredObject, SourceDocument.stored_object_id == StoredObject.id)
            .where(
                SourceDocument.workspace_id == workspace_id,
                SourceDocument.status != SourceStatus.DELETING,
            )
        )
        row = (await session.execute(stmt)).one()
        return int(row[0] or 0), int(row[1] or 0)

    async def list_owned_workspaces(self, owner_id: str) -> list[WorkspaceRecord]:
        async with self._session_factory() as session:
            stats_subq = (
                select(
                    SourceDocument.workspace_id.label("ws_id"),
                    func.count(SourceDocument.id).label("src_count"),
                    func.coalesce(func.sum(StoredObject.size_bytes), 0).label("used_bytes"),
                )
                .select_from(SourceDocument)
                .join(StoredObject, SourceDocument.stored_object_id == StoredObject.id)
                .where(
                    SourceDocument.owner_id == owner_id,
                    SourceDocument.status != SourceStatus.DELETING,
                )
                .group_by(SourceDocument.workspace_id)
                .subquery()
            )
            stmt = (
                select(
                    Workspace,
                    func.coalesce(stats_subq.c.src_count, 0),
                    func.coalesce(stats_subq.c.used_bytes, 0),
                )
                .outerjoin(stats_subq, Workspace.id == stats_subq.c.ws_id)
                .where(Workspace.owner_id == owner_id, Workspace.is_demo.is_(False))
                .order_by(Workspace.updated_at.desc())
            )
            rows = (await session.execute(stmt)).all()
            return [
                WorkspaceRecord(
                    id=ws.id,
                    owner_id=ws.owner_id,
                    name=ws.name,
                    is_demo=ws.is_demo,
                    source_count=int(src_count),
                    storage_used_bytes=int(used_bytes),
                    created_at=ws.created_at,
                    updated_at=ws.updated_at,
                )
                for ws, src_count, used_bytes in rows
            ]

    async def get_workspace(
        self,
        workspace_id: UUID,
        owner_id: str | None,
        *,
        allow_demo: bool = True,
    ) -> WorkspaceRecord | None:
        async with self._session_factory() as session:
            conditions = [Workspace.id == workspace_id]
            demo_cond = and_(
                Workspace.is_demo.is_(True),
                Workspace.owner_id == RESERVED_DEMO_OWNER_ID,
            )
            if owner_id is not None:
                owned_cond = and_(
                    Workspace.is_demo.is_(False),
                    Workspace.owner_id == owner_id,
                )
                if allow_demo:
                    conditions.append(or_(demo_cond, owned_cond))
                else:
                    conditions.append(owned_cond)
            else:
                if not allow_demo:
                    return None
                conditions.append(demo_cond)

            ws = (await session.execute(select(Workspace).where(*conditions))).scalar_one_or_none()
            if ws is None:
                return None
            src_count, used_bytes = await self._workspace_stats(session, ws.id)
            return WorkspaceRecord(
                id=ws.id,
                owner_id=ws.owner_id,
                name=ws.name,
                is_demo=ws.is_demo,
                source_count=src_count,
                storage_used_bytes=used_bytes,
                created_at=ws.created_at,
                updated_at=ws.updated_at,
            )

    async def create_workspace(self, owner_id: str, name: str) -> WorkspaceRecord:
        if owner_id == RESERVED_DEMO_OWNER_ID:
            raise ValueError("Cannot create non-demo workspace for reserved demo owner.")
        cleaned = name.strip()
        if not (1 <= len(cleaned) <= 120):
            raise ValueError("Workspace name must be between 1 and 120 characters.")
        async with self._session_factory() as session:
            now = _utcnow()
            ws = Workspace(
                id=uuid.uuid4(),
                owner_id=owner_id,
                name=cleaned,
                is_demo=False,
                created_at=now,
                updated_at=now,
            )
            session.add(ws)
            await session.commit()
            await session.refresh(ws)
            return WorkspaceRecord(
                id=ws.id,
                owner_id=ws.owner_id,
                name=ws.name,
                is_demo=ws.is_demo,
                source_count=0,
                storage_used_bytes=0,
                created_at=ws.created_at,
                updated_at=ws.updated_at,
            )

    async def rename_workspace(
        self, workspace_id: UUID, owner_id: str, name: str
    ) -> WorkspaceRecord | None:
        cleaned = name.strip()
        if not (1 <= len(cleaned) <= 120):
            raise ValueError("Workspace name must be between 1 and 120 characters.")
        async with self._session_factory() as session:
            stmt = (
                update(Workspace)
                .where(
                    Workspace.id == workspace_id,
                    Workspace.owner_id == owner_id,
                    Workspace.is_demo.is_(False),
                )
                .values(name=cleaned, updated_at=_utcnow())
                .returning(Workspace)
            )
            ws = (await session.execute(stmt)).scalar_one_or_none()
            if ws is None:
                await session.rollback()
                return None
            await session.commit()
            src_count, used_bytes = await self._workspace_stats(session, ws.id)
            return WorkspaceRecord(
                id=ws.id,
                owner_id=ws.owner_id,
                name=ws.name,
                is_demo=ws.is_demo,
                source_count=src_count,
                storage_used_bytes=used_bytes,
                created_at=ws.created_at,
                updated_at=ws.updated_at,
            )

    async def delete_workspace(
        self, workspace_id: UUID, owner_id: str
    ) -> list[DeletionResult] | None:
        async with self._session_factory() as session:
            ws = (
                await session.execute(
                    select(Workspace)
                    .where(
                        Workspace.id == workspace_id,
                        Workspace.owner_id == owner_id,
                        Workspace.is_demo.is_(False),
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if ws is None:
                await session.rollback()
                return None

            deleted_object_ids = (
                await session.execute(
                    delete(SourceDocument)
                    .where(
                        SourceDocument.workspace_id == workspace_id,
                        SourceDocument.owner_id == owner_id,
                    )
                    .returning(SourceDocument.stored_object_id)
                )
            ).scalars().all()

            ref_counts = Counter(deleted_object_ids)

            await session.execute(
                delete(Workspace).where(
                    Workspace.id == workspace_id,
                    Workspace.owner_id == owner_id,
                    Workspace.is_demo.is_(False),
                )
            )

            deletions: list[DeletionResult] = []
            now = _utcnow()
            for obj_id, dec in ref_counts.items():
                obj = (
                    await session.execute(
                        select(StoredObject)
                        .where(StoredObject.id == obj_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if obj is None:
                    continue
                obj.ref_count = max(0, obj.ref_count - int(dec))
                obj.updated_at = now
                if obj.ref_count == 0:
                    obj.state = "deleting"
                    deletions.append(
                        DeletionResult(
                            stored_object_id=obj.id,
                            object_key=obj.object_key,
                            should_delete_remote=True,
                        )
                    )

            await session.commit()
            return deletions

    @staticmethod
    def _conversation_scope(workspace_id: UUID, conversation_id: UUID, owner_id: str):
        return (
            Conversation.id == conversation_id,
            Conversation.workspace_id == workspace_id,
            Conversation.owner_id == owner_id,
        )

    @staticmethod
    def _message_scope(workspace_id: UUID, conversation_id: UUID, owner_id: str):
        return (
            Message.conversation_id == conversation_id,
            Message.workspace_id == workspace_id,
            Message.owner_id == owner_id,
        )

    @staticmethod
    def _to_conversation_record(row: Conversation) -> ConversationRecord:
        return ConversationRecord(
            row.id, row.workspace_id, row.owner_id, row.title, row.created_at, row.updated_at
        )

    @staticmethod
    def _to_message_record(row: Message) -> MessageRecord:
        return MessageRecord(
            row.id, row.conversation_id, row.workspace_id, row.owner_id, row.role, row.content,
            row.citations_json, row.retrieval_trace_json, row.abstained,
            row.original_question, row.rewritten_question, row.created_at,
            row.grounding_mode, row.web_citations_json,
        )

    @staticmethod
    def _to_audit_record(row: CurriculumAudit) -> CurriculumAuditRecord:
        return CurriculumAuditRecord(
            id=row.id, workspace_id=row.workspace_id, owner_id=row.owner_id,
            syllabus_source_id=row.syllabus_source_id,
            comparison_source_ids=row.comparison_source_ids, algorithm_version=row.algorithm_version,
            status=cast_status(AuditStatus, row.status), result_json=row.result_json,
            error_code=row.error_code, error_message=row.error_message,
            created_at=row.created_at, updated_at=row.updated_at,
        )

    async def list_curriculum_audits(
        self, workspace_id: UUID, owner_id: str | None, *, allow_demo: bool = True,
    ) -> list[AuditSummaryRecord]:
        workspace = await self.get_workspace(workspace_id, owner_id, allow_demo=allow_demo)
        if workspace is None:
            return []
        async with self._session_factory() as session:
            rows = await session.scalars(
                select(CurriculumAudit).where(
                    CurriculumAudit.workspace_id == workspace_id,
                    CurriculumAudit.owner_id == workspace.owner_id,
                ).order_by(CurriculumAudit.created_at.desc(), CurriculumAudit.id.desc())
            )
            return [self._to_audit_record(row).summary() for row in rows]

    async def get_curriculum_audit(
        self, workspace_id: UUID, audit_id: UUID, owner_id: str | None, *,
        allow_demo: bool = True,
    ) -> CurriculumAuditRecord | None:
        workspace = await self.get_workspace(workspace_id, owner_id, allow_demo=allow_demo)
        if workspace is None:
            return None
        async with self._session_factory() as session:
            row = await session.scalar(
                select(CurriculumAudit).where(
                    CurriculumAudit.id == audit_id,
                    CurriculumAudit.workspace_id == workspace_id,
                    CurriculumAudit.owner_id == workspace.owner_id,
                )
            )
            return self._to_audit_record(row) if row is not None else None

    async def create_curriculum_audit(
        self, workspace_id: UUID, owner_id: str, *, syllabus_source_id: UUID,
        comparison_source_ids: Sequence[UUID], algorithm_version: str,
    ) -> CurriculumAuditRecord:
        comparisons = list(dict.fromkeys(comparison_source_ids))
        candidate_ids = sorted({syllabus_source_id, *comparisons})
        async with self._session_factory() as session:
            workspace = await session.scalar(
                select(Workspace.id).where(
                    Workspace.id == workspace_id, Workspace.owner_id == owner_id,
                    Workspace.is_demo.is_(False),
                ).with_for_update(read=True, key_share=True)
            )
            if workspace is None:
                raise AppError(
                    status_code=404, code="WORKSPACE_NOT_FOUND", message="Workspace was not found.",
                )
            locked_sources = list(
                await session.scalars(
                    select(SourceDocument)
                    .where(
                        SourceDocument.id.in_(candidate_ids),
                        SourceDocument.workspace_id == workspace_id,
                        SourceDocument.owner_id == owner_id,
                    )
                    .order_by(SourceDocument.id.asc())
                    .with_for_update(read=True)
                )
            )
            by_id = {src.id: src for src in locked_sources}
            syllabus = by_id.get(syllabus_source_id)
            if (
                syllabus is None
                or syllabus.status != SourceStatus.READY
                or syllabus.doc_type != DocType.SYLLABUS
            ):
                raise AppError(
                    status_code=422, code="INVALID_SYLLABUS_SOURCE",
                    message="Select a ready syllabus source.",
                )
            if not comparisons or any(
                (comp := by_id.get(cid)) is None
                or comp.status != SourceStatus.READY
                or comp.doc_type not in (DocType.NOTES, DocType.PYQ)
                for cid in comparisons
            ):
                raise AppError(
                    status_code=422, code="INVALID_COMPARISON_SOURCES",
                    message="Select one or more ready lecture notes or PYQ sources.",
                )
            row = CurriculumAudit(
                workspace_id=workspace_id, owner_id=owner_id, syllabus_source_id=syllabus_source_id,
                comparison_source_ids=comparisons, algorithm_version=algorithm_version,
                status="processing", result_json={"topics": []},
            )
            session.add(row)
            await session.flush()
            record = self._to_audit_record(row)
            await session.commit()
            return record

    async def touch_curriculum_audit(
        self, audit_id: UUID, workspace_id: UUID, owner_id: str,
    ) -> bool:
        if owner_id == RESERVED_DEMO_OWNER_ID:
            return False
        async with self._session_factory() as session:
            touched_id = await session.scalar(
                update(CurriculumAudit)
                .where(
                    CurriculumAudit.id == audit_id,
                    CurriculumAudit.workspace_id == workspace_id,
                    CurriculumAudit.owner_id == owner_id,
                    CurriculumAudit.status == "processing",
                )
                .values(updated_at=_utcnow())
                .returning(CurriculumAudit.id)
            )
            await session.commit()
            return touched_id is not None

    async def reconcile_stale_audits(
        self, stale_before: datetime,
    ) -> list[CurriculumAuditRecord]:
        async with self._session_factory() as session:
            now = _utcnow()
            rows = await session.scalars(
                update(CurriculumAudit)
                .where(
                    CurriculumAudit.status == "processing",
                    CurriculumAudit.updated_at < stale_before,
                    CurriculumAudit.workspace_id == Workspace.id,
                    CurriculumAudit.owner_id == Workspace.owner_id,
                    Workspace.is_demo.is_(False),
                )
                .values(
                    status="failed",
                    result_json={"topics": []},
                    updated_at=now,
                    error_code=AUDIT_STALE_TIMEOUT_CODE,
                    error_message=AUDIT_STALE_TIMEOUT_MESSAGE,
                )
                .returning(CurriculumAudit)
            )
            records = [self._to_audit_record(row) for row in rows.all()]
            await session.commit()
            return records

    async def update_curriculum_audit(
        self, audit_id: UUID, workspace_id: UUID, owner_id: str, *, status: AuditStatus,
        result_json: dict[str, Any] | None = None, error_code: str | None = None,
        error_message: str | None = None,
    ) -> CurriculumAuditRecord | None:
        if owner_id == RESERVED_DEMO_OWNER_ID:
            return None
        fields = {
            "status": status, "error_code": error_code,
            "error_message": error_message, "updated_at": _utcnow(),
        }
        if result_json is not None:
            fields["result_json"] = result_json
        async with self._session_factory() as session:
            row = await session.scalar(
                update(CurriculumAudit).where(
                    CurriculumAudit.id == audit_id,
                    CurriculumAudit.workspace_id == workspace_id, CurriculumAudit.owner_id == owner_id,
                    CurriculumAudit.status == "processing",
                ).values(**fields).returning(CurriculumAudit)
            )
            record = self._to_audit_record(row) if row is not None else None
            await session.commit()
            return record

    async def seed_demo_audit(
        self, *, audit_id: UUID, workspace_id: UUID, syllabus_source_id: UUID,
        comparison_source_ids: Sequence[UUID], algorithm_version: str,
        result_json: dict[str, Any],
    ) -> None:
        source_ids = {syllabus_source_id, *comparison_source_ids}
        async with self._session_factory() as session:
            ids = await session.scalars(
                select(SourceDocument.id).join(
                    Workspace,
                    and_(Workspace.id == SourceDocument.workspace_id,
                         Workspace.owner_id == SourceDocument.owner_id),
                ).where(
                    SourceDocument.id.in_(source_ids),
                    SourceDocument.workspace_id == workspace_id,
                    SourceDocument.owner_id == RESERVED_DEMO_OWNER_ID,
                    Workspace.is_demo.is_(True),
                ).with_for_update(read=True, key_share=True)
            )
            if set(ids) != source_ids:
                return
            fields = {
                "syllabus_source_id": syllabus_source_id,
                "comparison_source_ids": list(comparison_source_ids),
                "algorithm_version": algorithm_version, "status": "ready",
                "result_json": result_json, "error_code": None, "error_message": None,
                "updated_at": _utcnow(),
            }
            stmt = pg_insert(CurriculumAudit).values(
                id=audit_id, workspace_id=workspace_id, owner_id=RESERVED_DEMO_OWNER_ID, **fields,
            )
            await session.execute(stmt.on_conflict_do_update(
                index_elements=[CurriculumAudit.id], set_=fields,
                where=and_(
                    CurriculumAudit.workspace_id == workspace_id,
                    CurriculumAudit.owner_id == RESERVED_DEMO_OWNER_ID,
                ),
            ))
            await session.commit()

    async def list_conversations(
        self, workspace_id: UUID, owner_id: str
    ) -> list[ConversationRecord]:
        stmt = (
            select(Conversation)
            .where(Conversation.workspace_id == workspace_id, Conversation.owner_id == owner_id)
            .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
        )
        async with self._session_factory() as session:
            return [self._to_conversation_record(row) for row in await session.scalars(stmt)]

    async def _new_conversation(
        self, session: AsyncSession, workspace_id: UUID, owner_id: str,
        conversation_id: UUID, title: str | None,
    ) -> Conversation:
        workspace = await session.scalar(
            select(Workspace).where(
                Workspace.id == workspace_id,
                or_(
                    Workspace.owner_id == owner_id,
                    and_(Workspace.is_demo.is_(True), Workspace.owner_id == RESERVED_DEMO_OWNER_ID),
                ),
            ).with_for_update(read=True, key_share=True)
        )
        require_conversation_workspace(
            exists=workspace is not None,
            is_demo=workspace is not None and workspace.is_demo,
        )
        now = _utcnow()
        row = Conversation(
            id=conversation_id, workspace_id=workspace_id, owner_id=owner_id,
            title=conversation_title(title), created_at=now, updated_at=now,
        )
        session.add(row)
        return row

    async def create_conversation(
        self, workspace_id: UUID, owner_id: str, title: str | None
    ) -> ConversationRecord:
        async with self._session_factory.begin() as session:
            row = await self._new_conversation(session, workspace_id, owner_id, uuid.uuid4(), title)
            return self._to_conversation_record(row)

    async def get_conversation(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str
    ) -> ConversationRecord | None:
        scope = self._conversation_scope(workspace_id, conversation_id, owner_id)
        async with self._session_factory() as session:
            row = await session.scalar(select(Conversation).where(*scope))
            return self._to_conversation_record(row) if row else None

    async def delete_conversation(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str
    ) -> bool:
        scope = self._conversation_scope(workspace_id, conversation_id, owner_id)
        async with self._session_factory.begin() as session:
            deleted_id = await session.scalar(
                delete(Conversation).where(*scope).returning(Conversation.id)
            )
            return deleted_id is not None

    async def list_messages(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str,
        *, limit: int = 50, before: datetime | str | None = None,
    ) -> MessagesPageRecord:
        cursor = parse_message_cursor(before)
        conversation_scope = self._conversation_scope(workspace_id, conversation_id, owner_id)
        stmt = (
            select(Message)
            .where(*self._message_scope(workspace_id, conversation_id, owner_id))
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(limit + 1)
        )
        if cursor is not None:
            cursor_ts, cursor_id = cursor
            if cursor_id is not None:
                stmt = stmt.where(tuple_(Message.created_at, Message.id) < (cursor_ts, cursor_id))
            else:
                stmt = stmt.where(Message.created_at < cursor_ts)
        async with self._session_factory.begin() as session:
            existing_id = await session.scalar(
                select(Conversation.id).where(*conversation_scope)
                .with_for_update(read=True, key_share=True)
            )
            if existing_id is None:
                raise conversation_not_found()
            rows = (await session.scalars(stmt)).all()
            page = [self._to_message_record(row) for row in reversed(rows[:limit])]
            next_before = (
                format_message_cursor(page[0].created_at, page[0].id)
                if len(rows) > limit and page
                else None
            )
            return MessagesPageRecord(page, next_before)

    async def get_recent_history(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str, *, max_turns: int
    ) -> list[MessageRecord]:
        if not max_turns:
            return []
        stmt = (
            select(Message)
            .where(*self._message_scope(workspace_id, conversation_id, owner_id))
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit((max_turns + 1) * 4)
        )
        async with self._session_factory() as session:
            rows = (await session.scalars(stmt)).all()
            records_desc = [self._to_message_record(row) for row in rows]
            return take_recent_turns_desc(records_desc, max_turns)

    async def append_qa_turn(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str, *,
        user_content: str, assistant_content: str, citations_json: list[dict[str, Any]],
        retrieval_trace_json: list[dict[str, Any]], abstained: bool,
        original_question: str, rewritten_question: str,
        new_conversation_title: str | None = None,
        grounding_mode: str = "sources",
        web_citations_json: Sequence[dict[str, Any]] = (),
    ) -> tuple[MessageRecord, MessageRecord]:
        scope = self._conversation_scope(workspace_id, conversation_id, owner_id)
        async with self._session_factory.begin() as session:
            if new_conversation_title is not None:
                row = await self._new_conversation(
                    session, workspace_id, owner_id, conversation_id, new_conversation_title
                )
                await session.flush()
                latest = row.updated_at
            else:
                latest = await session.scalar(
                    select(Conversation.updated_at).where(*scope).with_for_update()
                )
                if latest is None:
                    raise conversation_not_found()
                # Cover pre-existing rows whose timestamps may be newer than updated_at.
                newest_message = await session.scalar(
                    select(func.max(Message.created_at))
                    .where(*self._message_scope(workspace_id, conversation_id, owner_id))
                )
                if newest_message is not None:
                    latest = max(latest, newest_message)

            step = timedelta(microseconds=1)
            user_time = max(_utcnow(), latest + step)
            assistant_time = user_time + step
            ownership = {
                "conversation_id": conversation_id, "workspace_id": workspace_id,
                "owner_id": owner_id,
            }
            user = Message(
                **ownership, id=uuid.uuid4(), role=MessageRole.USER, content=user_content,
                original_question=original_question, rewritten_question=rewritten_question,
                citations_json=[], retrieval_trace_json=[], abstained=False,
                grounding_mode="sources", web_citations_json=[], created_at=user_time,
            )
            assistant = Message(
                **ownership, id=uuid.uuid4(), role=MessageRole.ASSISTANT, content=assistant_content,
                citations_json=citations_json, retrieval_trace_json=retrieval_trace_json,
                abstained=abstained, grounding_mode=grounding_mode,
                web_citations_json=list(web_citations_json), created_at=assistant_time,
            )
            session.add_all((user, assistant))
            await session.execute(
                update(Conversation).where(*scope).values(updated_at=assistant_time)
            )
            return self._to_message_record(user), self._to_message_record(assistant)

    async def delete_user_message(
        self, workspace_id: UUID, conversation_id: UUID, message_id: UUID, owner_id: str
    ) -> None:
        scope = (*self._message_scope(workspace_id, conversation_id, owner_id),
                 Message.id == message_id)
        async with self._session_factory.begin() as session:
            role = await session.scalar(select(Message.role).where(*scope).with_for_update())
            require_user_message(role)
            await session.execute(delete(Message).where(*scope, Message.role == MessageRole.USER))

    async def get_user_quota_usage(self, owner_id: str) -> UserQuotaSnapshot:
        async with self._session_factory() as session:
            stmt = (
                select(
                    func.count(SourceDocument.id),
                    func.coalesce(func.sum(StoredObject.size_bytes), 0),
                )
                .select_from(SourceDocument)
                .join(StoredObject, SourceDocument.stored_object_id == StoredObject.id)
                .where(
                    SourceDocument.owner_id == owner_id,
                    SourceDocument.status != SourceStatus.DELETING,
                )
            )
            row = (await session.execute(stmt)).one()
            return UserQuotaSnapshot(
                active_sources=int(row[0] or 0),
                logical_storage_bytes=int(row[1] or 0),
            )

    async def get_global_object_storage_bytes(self) -> int:
        async with self._session_factory() as session:
            stmt = select(func.coalesce(func.sum(StoredObject.size_bytes), 0)).where(
                StoredObject.state.in_(("ready", "uploading", "deleting"))
            )
            val = (await session.execute(stmt)).scalar_one()
            return int(val or 0)

    async def reserve_pdf_transfer(self, month: int, size: int, limit: int) -> bool:
        if size > limit:
            return False
        usage = PdfTransferUsage
        stmt = pg_insert(usage).values(month_utc=month, reserved_bytes=size)
        stmt = stmt.on_conflict_do_update(
            index_elements=[usage.month_utc],
            set_={"reserved_bytes": usage.reserved_bytes + size},
            where=usage.reserved_bytes + size <= limit,
        ).returning(usage.month_utc)
        async with self._session_factory.begin() as session:
            return (await session.scalar(stmt)) is not None

    async def get_global_db_usage_bytes(self) -> int:
        async with self._session_factory() as session:
            val = (
                await session.execute(text("SELECT pg_database_size(current_database())"))
            ).scalar_one()
            return int(val or 0)

    async def acquire_or_create_stored_object(
        self,
        *,
        sha256: str,
        size_bytes: int,
        object_key: str,
    ) -> AcquiredObjectResult:
        deadline = time.monotonic() + 30.0
        lock_key = _digest_lock_key(sha256)
        while True:
            async with self._session_factory() as session:
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": lock_key},
                )
                existing = (
                    await session.execute(
                        select(StoredObject)
                        .where(StoredObject.sha256 == sha256)
                        .with_for_update()
                    )
                ).scalar_one_or_none()

                now = _utcnow()
                if existing is None:
                    obj = StoredObject(
                        id=uuid.uuid4(),
                        sha256=sha256,
                        object_key=object_key,
                        size_bytes=size_bytes,
                        ref_count=0,
                        state="uploading",
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(obj)
                    await session.commit()
                    await session.refresh(obj)
                    return AcquiredObjectResult(
                        stored_object=self._to_object_record(obj),
                        already_existed=False,
                    )

                if existing.state == "ready":
                    existing.ref_count += 1
                    existing.updated_at = now
                    await session.commit()
                    await session.refresh(existing)
                    return AcquiredObjectResult(
                        stored_object=self._to_object_record(existing),
                        already_existed=True,
                    )

                if existing.state == "failed":
                    existing.state = "uploading"
                    existing.size_bytes = size_bytes
                    existing.object_key = object_key
                    existing.ref_count = 0
                    existing.updated_at = now
                    await session.commit()
                    await session.refresh(existing)
                    return AcquiredObjectResult(
                        stored_object=self._to_object_record(existing),
                        already_existed=False,
                    )

                await session.rollback()

            if time.monotonic() >= deadline:
                raise AppError(
                    status_code=503,
                    code="OBJECT_BUSY",
                    message="Concurrent object operation timed out. Please retry.",
                    retryable=True,
                )
            await asyncio.sleep(0.05)

    async def _check_source_capacity(
        self, session: AsyncSession, owner_id: str, size: int,
    ) -> None:
        # Serialize the final quota check through commit across all of an owner's spaces.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(71, hashtext(:owner))"), {"owner": owner_id}
        )
        count, used = (await session.execute(
            select(func.count(SourceDocument.id), func.coalesce(func.sum(StoredObject.size_bytes), 0))
            .select_from(SourceDocument).join(StoredObject)
            .where(SourceDocument.owner_id == owner_id, SourceDocument.status != SourceStatus.DELETING)
        )).one()
        if count >= self._max_user_sources:
            raise AppError(status_code=422, code="USER_SOURCE_QUOTA_EXCEEDED",
                           message="Account source limit reached.")
        if used + size > self._max_user_bytes:
            raise AppError(status_code=422, code="USER_STORAGE_QUOTA_EXCEEDED",
                           message="Account storage limit reached.")

    async def mark_stored_object_ready_and_create_source(
        self,
        *,
        stored_object_id: UUID,
        workspace_id: UUID,
        owner_id: str,
        filename: str,
        doc_type: DocType,
    ) -> SourceRecord:
        async with self._session_factory() as session:
            obj = (
                await session.execute(
                    select(StoredObject)
                    .where(StoredObject.id == stored_object_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            ws = (
                await session.execute(
                    select(Workspace).where(
                        Workspace.id == workspace_id,
                        Workspace.owner_id == owner_id,
                        Workspace.is_demo.is_(False),
                    )
                )
            ).scalar_one_or_none()
            if obj is None or ws is None:
                await session.rollback()
                raise AppError(
                    status_code=404,
                    code="WORKSPACE_NOT_FOUND",
                    message="Workspace was not found.",
                )
            await self._check_source_capacity(session, owner_id, obj.size_bytes)
            now = _utcnow()
            obj.state = "ready"
            obj.ref_count += 1
            obj.updated_at = now
            ws.updated_at = now

            src = SourceDocument(
                id=uuid.uuid4(),
                workspace_id=workspace_id,
                owner_id=owner_id,
                stored_object_id=stored_object_id,
                filename=filename,
                doc_type=doc_type,
                status=SourceStatus.PENDING,
                total_pages=None,
                processed_pages=0,
                retryable=False,
                extraction_summary={},
                created_at=now,
                updated_at=now,
                heartbeat_at=now,
            )
            session.add(src)
            await session.commit()
            await session.refresh(src)
            return self._to_source_record(src, obj)

    async def create_source_for_existing_object(
        self,
        *,
        stored_object_id: UUID,
        workspace_id: UUID,
        owner_id: str,
        filename: str,
        doc_type: DocType,
    ) -> SourceRecord:
        async with self._session_factory() as session:
            obj = (
                await session.execute(
                    select(StoredObject).where(StoredObject.id == stored_object_id)
                )
            ).scalar_one_or_none()
            ws = (
                await session.execute(
                    select(Workspace).where(
                        Workspace.id == workspace_id,
                        Workspace.owner_id == owner_id,
                        Workspace.is_demo.is_(False),
                    )
                )
            ).scalar_one_or_none()
            if obj is None or ws is None:
                await session.rollback()
                raise AppError(
                    status_code=404,
                    code="WORKSPACE_NOT_FOUND",
                    message="Workspace was not found.",
                )
            await self._check_source_capacity(session, owner_id, obj.size_bytes)
            now = _utcnow()
            ws.updated_at = now
            src = SourceDocument(
                id=uuid.uuid4(),
                workspace_id=workspace_id,
                owner_id=owner_id,
                stored_object_id=stored_object_id,
                filename=filename,
                doc_type=doc_type,
                status=SourceStatus.PENDING,
                total_pages=None,
                processed_pages=0,
                retryable=False,
                extraction_summary={},
                created_at=now,
                updated_at=now,
                heartbeat_at=now,
            )
            session.add(src)
            await session.commit()
            await session.refresh(src)
            return self._to_source_record(src, obj)

    async def rollback_failed_upload(self, stored_object_id: UUID) -> None:
        async with self._session_factory() as session:
            obj = (
                await session.execute(
                    select(StoredObject)
                    .where(StoredObject.id == stored_object_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if obj is not None:
                if obj.ref_count == 0:
                    await session.delete(obj)
                else:
                    obj.state = "failed"
                    obj.updated_at = _utcnow()
            await session.commit()

    async def release_unused_object_ref(
        self, stored_object_id: UUID
    ) -> DeletionResult | None:
        async with self._session_factory() as session:
            obj = (
                await session.execute(
                    select(StoredObject)
                    .where(StoredObject.id == stored_object_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if obj is None:
                await session.rollback()
                return None
            obj.ref_count = max(0, obj.ref_count - 1)
            obj.updated_at = _utcnow()
            should_delete = obj.ref_count == 0
            if should_delete:
                obj.state = "deleting"
            result = DeletionResult(
                stored_object_id=obj.id,
                object_key=obj.object_key,
                should_delete_remote=should_delete,
            )
            await session.commit()
            return result

    async def delete_stored_object_row(self, stored_object_id: UUID) -> None:
        async with self._session_factory() as session:
            await session.execute(
                delete(StoredObject).where(
                    StoredObject.id == stored_object_id,
                    StoredObject.ref_count == 0,
                )
            )
            await session.commit()

    async def get_stored_object(self, stored_object_id: UUID) -> StoredObjectRecord | None:
        async with self._session_factory() as session:
            obj = (
                await session.execute(
                    select(StoredObject).where(StoredObject.id == stored_object_id)
                )
            ).scalar_one_or_none()
            return self._to_object_record(obj) if obj else None

    async def list_sources(
        self,
        workspace_id: UUID,
        owner_id: str | None,
        *,
        allow_demo: bool = True,
    ) -> list[SourceRecord]:
        ws = await self.get_workspace(workspace_id, owner_id, allow_demo=allow_demo)
        if ws is None:
            return []
        effective_owner = RESERVED_DEMO_OWNER_ID if ws.is_demo else ws.owner_id
        async with self._session_factory() as session:
            stmt = (
                select(SourceDocument, StoredObject)
                .join(StoredObject, SourceDocument.stored_object_id == StoredObject.id)
                .where(
                    SourceDocument.workspace_id == workspace_id,
                    SourceDocument.owner_id == effective_owner,
                )
                .order_by(SourceDocument.created_at.desc())
            )
            rows = (await session.execute(stmt)).all()
            return [self._to_source_record(src, obj) for src, obj in rows]

    async def get_source(
        self,
        workspace_id: UUID,
        source_id: UUID,
        owner_id: str | None,
        *,
        allow_demo: bool = True,
    ) -> SourceRecord | None:
        ws = await self.get_workspace(workspace_id, owner_id, allow_demo=allow_demo)
        if ws is None:
            return None
        effective_owner = RESERVED_DEMO_OWNER_ID if ws.is_demo else ws.owner_id
        async with self._session_factory() as session:
            stmt = (
                select(SourceDocument, StoredObject)
                .join(StoredObject, SourceDocument.stored_object_id == StoredObject.id)
                .where(
                    SourceDocument.id == source_id,
                    SourceDocument.workspace_id == workspace_id,
                    SourceDocument.owner_id == effective_owner,
                )
            )
            row = (await session.execute(stmt)).one_or_none()
            if row is None:
                return None
            return self._to_source_record(row[0], row[1])

    async def get_source_by_id(self, source_id: UUID) -> SourceRecord | None:
        async with self._session_factory() as session:
            stmt = (
                select(SourceDocument, StoredObject)
                .join(StoredObject, SourceDocument.stored_object_id == StoredObject.id)
                .where(SourceDocument.id == source_id)
            )
            row = (await session.execute(stmt)).one_or_none()
            if row is None:
                return None
            return self._to_source_record(row[0], row[1])

    @staticmethod
    def _attempt_conditions(
        source_id: UUID, expected_attempt: int, expected_status: SourceStatus | None
    ):
        conditions = [
            SourceDocument.id == source_id,
            SourceDocument.ingestion_attempt == expected_attempt,
            SourceDocument.status != SourceStatus.DELETING,
        ]
        if expected_status is not None:
            conditions.append(SourceDocument.status == expected_status)
        return conditions

    async def _lock_source_for_attempt(
        self,
        session: AsyncSession,
        source_id: UUID,
        workspace_id: UUID,
        owner_id: str,
        expected_attempt: int,
        expected_status: SourceStatus | None,
    ) -> None:
        # The row lock serializes chunk writes with a retry, stale transition or deletion.
        source = await session.scalar(
            select(SourceDocument.id)
            .where(
                *self._attempt_conditions(source_id, expected_attempt, expected_status),
                SourceDocument.workspace_id == workspace_id,
                SourceDocument.owner_id == owner_id,
            )
            .with_for_update()
        )
        if source is None:
            raise SourceAbortedError()

    @staticmethod
    def _chunk_scope(source_id: UUID, workspace_id: UUID, owner_id: str):
        return (
            Chunk.source_id == source_id,
            Chunk.workspace_id == workspace_id,
            Chunk.owner_id == owner_id,
        )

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
    ) -> SourceRecord:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(SourceDocument, StoredObject)
                    .join(StoredObject, SourceDocument.stored_object_id == StoredObject.id)
                    .where(*self._attempt_conditions(source_id, expected_attempt, expected_status))
                    .with_for_update(of=SourceDocument)
                )
            ).one_or_none()
            if row is None:
                raise SourceAbortedError()
            src, obj = row
            if start_new_attempt:
                src.ingestion_attempt += 1
            now = _utcnow()
            if status is not None:
                src.status = status
            if total_pages is not None:
                src.total_pages = total_pages
            if processed_pages is not None:
                src.processed_pages = processed_pages
            if extraction_summary is not None:
                src.extraction_summary = dict(extraction_summary)
            if clear_error:
                src.error_code = None
                src.error_message = None
            else:
                if error_code is not None:
                    src.error_code = error_code
                if error_message is not None:
                    src.error_message = error_message
            if retryable is not None:
                src.retryable = retryable
            src.updated_at = now
            if touch_heartbeat:
                src.heartbeat_at = now
            record = self._to_source_record(src, obj)
            await session.commit()
            return record

    async def reset_source_for_retry(
        self,
        workspace_id: UUID,
        source_id: UUID,
        owner_id: str,
    ) -> SourceRecord | None:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(SourceDocument, StoredObject)
                    .join(StoredObject, SourceDocument.stored_object_id == StoredObject.id)
                    .where(
                        SourceDocument.id == source_id,
                        SourceDocument.workspace_id == workspace_id,
                        SourceDocument.owner_id == owner_id,
                    )
                    .with_for_update()
                )
            ).one_or_none()
            if row is None:
                await session.rollback()
                return None
            src, obj = row
            if src.status != SourceStatus.FAILED or not src.retryable:
                await session.rollback()
                raise AppError(
                    status_code=409,
                    code="SOURCE_NOT_RETRYABLE",
                    message="Only retryable failed sources can be retried.",
                )
            now = _utcnow()
            src.status = SourceStatus.PENDING
            src.ingestion_attempt += 1
            src.total_pages = None
            src.processed_pages = 0
            src.extraction_summary = {}
            src.error_code = None
            src.error_message = None
            src.retryable = False
            src.updated_at = now
            src.heartbeat_at = now
            await session.commit()
            await session.refresh(src)
            return self._to_source_record(src, obj)

    async def replace_source_chunks(
        self,
        source_id: UUID,
        workspace_id: UUID,
        owner_id: str,
        chunks: list[ChunkCreate],
        *,
        expected_attempt: int,
        expected_status: SourceStatus | None = None,
    ) -> list[ChunkRecord]:
        async with self._session_factory() as session:
            await self._lock_source_for_attempt(
                session, source_id, workspace_id, owner_id, expected_attempt, expected_status
            )
            await session.execute(delete(Chunk).where(*self._chunk_scope(
                source_id, workspace_id, owner_id
            )))
            now = _utcnow()
            orm_chunks = [
                Chunk(
                    id=uuid.uuid4(),
                    workspace_id=workspace_id,
                    source_id=source_id,
                    owner_id=owner_id,
                    ordinal=c.ordinal,
                    text=c.text,
                    section_heading=c.section_heading,
                    content_type=c.content_type,
                    page_start=c.page_start,
                    page_end=c.page_end,
                    page_segments_json=list(c.page_segments_json),
                    extraction_method=c.extraction_method,
                    embedding=c.embedding,
                    content_sha256=c.content_sha256,
                    created_at=now,
                )
                for c in chunks
            ]
            session.add_all(orm_chunks)
            await session.commit()
            return [self._to_chunk_record(c) for c in orm_chunks]

    async def delete_source_chunks(
        self,
        source_id: UUID,
        workspace_id: UUID,
        owner_id: str,
        *,
        expected_attempt: int,
        expected_status: SourceStatus,
    ) -> None:
        async with self._session_factory.begin() as session:
            await self._lock_source_for_attempt(
                session, source_id, workspace_id, owner_id, expected_attempt, expected_status
            )
            await session.execute(delete(Chunk).where(*self._chunk_scope(
                source_id, workspace_id, owner_id
            )))

    async def list_source_chunks(
        self,
        workspace_id: UUID,
        source_id: UUID,
        owner_id: str | None,
        *,
        allow_demo: bool = True,
    ) -> list[ChunkRecord]:
        src = await self.get_source(workspace_id, source_id, owner_id, allow_demo=allow_demo)
        if src is None:
            return []
        async with self._session_factory() as session:
            stmt = (
                select(Chunk)
                .where(
                    Chunk.source_id == source_id,
                    Chunk.workspace_id == workspace_id,
                    Chunk.owner_id == src.owner_id,
                )
                .order_by(Chunk.ordinal.asc())
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._to_chunk_record(c) for c in rows]

    async def list_chunks_for_indexing(
        self, source_id: UUID, workspace_id: UUID, owner_id: str
    ) -> list[ChunkRecord]:
        async with self._session_factory() as session:
            stmt = (
                select(Chunk)
                .where(*self._chunk_scope(source_id, workspace_id, owner_id))
                .order_by(Chunk.ordinal)
            )
            rows = (await session.scalars(stmt)).all()
            return [self._to_chunk_record(chunk) for chunk in rows]

    async def update_chunk_embeddings(
        self,
        source_id: UUID,
        workspace_id: UUID,
        owner_id: str,
        embeddings: list[tuple[UUID, list[float]]],
        *,
        expected_attempt: int,
    ) -> int:
        vectors = dict(embeddings)
        async with self._session_factory.begin() as session:
            await self._lock_source_for_attempt(
                session, source_id, workspace_id, owner_id, expected_attempt, SourceStatus.INDEXING
            )
            if not vectors:
                return 0
            table = Chunk.__table__
            batch = values(
                column("chunk_id", table.c.id.type),
                column("embedding", table.c.embedding.type),
                name="batch",
            ).data(list(vectors.items()))
            stmt = (
                update(table)
                .where(*self._chunk_scope(source_id, workspace_id, owner_id), table.c.id == batch.c.chunk_id)
                .values(embedding=cast(batch.c.embedding, table.c.embedding.type))
                .returning(table.c.id)
            )
            return len((await session.scalars(stmt)).all())

    async def count_unembedded_chunks(
        self, source_id: UUID, workspace_id: UUID, owner_id: str
    ) -> int:
        async with self._session_factory() as session:
            count = await session.scalar(
                select(func.count()).select_from(Chunk).where(
                    *self._chunk_scope(source_id, workspace_id, owner_id),
                    or_(
                        Chunk.embedding.is_(None),
                        func.vector_dims(Chunk.embedding) != SCHEMA_EMBEDDING_DIMENSIONS,
                    ),
                )
            )
            return count or 0

    async def resolve_ready_source_ids(
        self,
        workspace_id: UUID,
        owner_id: str | None,
        selected_source_ids: Sequence[UUID] | None,
        *,
        allow_demo: bool = True,
    ) -> list[UUID]:
        workspace = await self.get_workspace(workspace_id, owner_id, allow_demo=allow_demo)
        if workspace is None:
            raise AppError(
                status_code=404, code="WORKSPACE_NOT_FOUND", message="Workspace was not found."
            )
        stmt = (
            select(SourceDocument.id, SourceDocument.status)
            .where(
                SourceDocument.workspace_id == workspace_id,
                SourceDocument.owner_id == workspace.owner_id,
            )
            .order_by(SourceDocument.id)
        )
        if selected_source_ids:
            stmt = stmt.where(SourceDocument.id.in_(selected_source_ids))
        async with self._session_factory() as session:
            return filter_ready_source_selection(
                (await session.execute(stmt)).tuples().all(), selected_source_ids
            )

    @staticmethod
    def _ready_candidate_statement(
        workspace_id: UUID, owner_id: str, source_ids: Sequence[UUID]
    ) -> Select:
        return (
            select(
                Chunk.id.label("chunk_id"),
                Chunk.source_id,
                SourceDocument.filename.label("source_name"),
                Chunk.workspace_id,
                Chunk.owner_id,
                Chunk.ordinal,
                Chunk.text,
                Chunk.section_heading,
                Chunk.content_type,
                Chunk.page_start,
                Chunk.page_end,
                Chunk.page_segments_json,
                Chunk.extraction_method,
            )
            .join(
                SourceDocument,
                and_(
                    SourceDocument.id == Chunk.source_id,
                    SourceDocument.workspace_id == Chunk.workspace_id,
                    SourceDocument.owner_id == Chunk.owner_id,
                ),
            )
            .where(
                Chunk.workspace_id == workspace_id,
                Chunk.owner_id == owner_id,
                SourceDocument.status == SourceStatus.READY,
                Chunk.source_id.in_(source_ids),
            )
        )

    @staticmethod
    async def _fetch_candidates(session: AsyncSession, stmt: Select) -> list[ChunkCandidate]:
        rows = (await session.execute(stmt)).mappings()
        return [ChunkCandidate(rank=rank, **row) for rank, row in enumerate(rows, 1)]

    @staticmethod
    async def _enable_iterative_hnsw(session: AsyncSession) -> bool:
        try:
            # A failed SET aborts its transaction. Keep the exact fallback usable.
            async with session.begin_nested():
                await session.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) not in {"42704", "42602", "22023"}:
                raise
            return False
        return True

    async def search_dense_chunks(
        self,
        workspace_id: UUID,
        owner_id: str | None,
        query_embedding: list[float],
        *,
        source_ids: Sequence[UUID],
        limit: int,
        allow_demo: bool = True,
    ) -> list[ChunkCandidate]:
        if not source_ids or limit <= 0:
            return []
        workspace = await self.get_workspace(workspace_id, owner_id, allow_demo=allow_demo)
        if workspace is None:
            return []
        distance = Chunk.embedding.cosine_distance(query_embedding)
        stmt = (
            self._ready_candidate_statement(workspace_id, workspace.owner_id, source_ids)
            .add_columns((1.0 - distance).label("raw_score"))
            .where(Chunk.embedding.is_not(None))
            .limit(limit)
        )
        async with self._session_factory.begin() as session:
            if await self._enable_iterative_hnsw(session):
                ranked = await self._fetch_candidates(
                    session, stmt.order_by(distance.asc(), Chunk.id.asc())
                )
                if len(ranked) == limit:
                    return ranked

            # The added constant prevents use of the global HNSW ordering.
            exact_distance = distance + literal_column("0.0")
            return await self._fetch_candidates(
                session, stmt.order_by(exact_distance.asc(), Chunk.id.asc())
            )

    async def search_lexical_chunks(
        self,
        workspace_id: UUID,
        owner_id: str | None,
        query_text: str,
        *,
        source_ids: Sequence[UUID],
        limit: int,
        allow_demo: bool = True,
    ) -> list[ChunkCandidate]:
        if not source_ids or not query_text.strip() or limit <= 0:
            return []
        workspace = await self.get_workspace(workspace_id, owner_id, allow_demo=allow_demo)
        if workspace is None:
            return []
        # Match the generated tsvector's regconfig and bind the untrusted query text.
        ts_query = func.websearch_to_tsquery(literal_column("'english'::regconfig"), query_text)
        score = func.ts_rank_cd(Chunk.search_tsv, ts_query)
        stmt = (
            self._ready_candidate_statement(workspace_id, workspace.owner_id, source_ids)
            .add_columns(score.label("raw_score"))
            .where(Chunk.search_tsv.bool_op("@@")(ts_query))
            .order_by(score.desc(), Chunk.id.asc())
            .limit(limit)
        )
        async with self._session_factory() as session:
            return await self._fetch_candidates(session, stmt)

    async def mark_source_deleting(
        self,
        workspace_id: UUID,
        source_id: UUID,
        owner_id: str,
    ) -> SourceRecord | None:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(SourceDocument, StoredObject)
                    .join(StoredObject, SourceDocument.stored_object_id == StoredObject.id)
                    .where(
                        SourceDocument.id == source_id,
                        SourceDocument.workspace_id == workspace_id,
                        SourceDocument.owner_id == owner_id,
                    )
                    .with_for_update()
                )
            ).one_or_none()
            if row is None:
                await session.rollback()
                return None
            src, obj = row
            if src.status != SourceStatus.DELETING:
                now = _utcnow()
                src.status = SourceStatus.DELETING
                src.updated_at = now
                src.heartbeat_at = now
                await session.commit()
                await session.refresh(src)
            else:
                await session.rollback()
            return self._to_source_record(src, obj)

    async def finalize_source_deletion(self, source_id: UUID) -> DeletionResult | None:
        async with self._session_factory() as session:
            src = (
                await session.execute(
                    select(SourceDocument)
                    .where(SourceDocument.id == source_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if src is None:
                await session.rollback()
                return None
            obj = (
                await session.execute(
                    select(StoredObject)
                    .where(StoredObject.id == src.stored_object_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()

            await session.execute(delete(Chunk).where(Chunk.source_id == source_id))
            await session.execute(
                delete(SourceDocument).where(SourceDocument.id == source_id)
            )

            if obj is None:
                await session.commit()
                return None

            obj.ref_count = max(0, obj.ref_count - 1)
            obj.updated_at = _utcnow()
            should_delete = obj.ref_count == 0
            if should_delete:
                obj.state = "deleting"
            result = DeletionResult(
                stored_object_id=obj.id,
                object_key=obj.object_key,
                should_delete_remote=should_delete,
            )
            await session.commit()
            return result

    async def reconcile_stale_sources(
        self,
        stale_before: datetime,
    ) -> list[SourceRecord]:
        async with self._session_factory() as session:
            now = _utcnow()
            stmt = (
                select(SourceDocument, StoredObject)
                .join(StoredObject, SourceDocument.stored_object_id == StoredObject.id)
                .where(
                    SourceDocument.status.in_((SourceStatus.PARSING, SourceStatus.INDEXING)),
                    SourceDocument.heartbeat_at < stale_before,
                )
                .with_for_update()
            )
            rows = (await session.execute(stmt)).all()
            updated: list[SourceRecord] = []
            for src, obj in rows:
                src.status = SourceStatus.FAILED
                src.error_code = "INGESTION_STALE_TIMEOUT"
                src.error_message = (
                    "Document processing stalled without progress. Please retry."
                )
                src.retryable = True
                src.updated_at = now
                updated.append(self._to_source_record(src, obj))
            await session.commit()
            return updated

    async def reconcile_interrupted_on_startup(
        self,
    ) -> tuple[list[SourceRecord], list[UUID]]:
        async with self._session_factory() as session:
            now = _utcnow()
            stmt = (
                select(SourceDocument, StoredObject)
                .join(StoredObject, SourceDocument.stored_object_id == StoredObject.id)
                .where(
                    or_(
                        SourceDocument.status.in_(
                            (
                                SourceStatus.PENDING,
                                SourceStatus.PARSING,
                                SourceStatus.INDEXING,
                                SourceStatus.DELETING,
                            )
                        ),
                        and_(
                            SourceDocument.status == SourceStatus.READY,
                            select(Chunk.id)
                            .where(
                                Chunk.source_id == SourceDocument.id,
                                Chunk.embedding.is_(None),
                            )
                            .exists(),
                        ),
                    )
                )
                .with_for_update()
            )
            rows = (await session.execute(stmt)).all()
            interrupted: list[SourceRecord] = []
            deleting_ids: list[UUID] = []
            for src, obj in rows:
                if src.status == SourceStatus.DELETING:
                    deleting_ids.append(src.id)
                elif src.status == SourceStatus.READY:
                    src.status = SourceStatus.FAILED
                    src.error_code = REINDEX_REQUIRED_CODE
                    is_demo = src.owner_id == RESERVED_DEMO_OWNER_ID
                    src.error_message = (
                        DEMO_REINDEX_REQUIRED_MESSAGE if is_demo else REINDEX_REQUIRED_MESSAGE
                    )
                    src.retryable = not is_demo
                    src.updated_at = now
                    interrupted.append(self._to_source_record(src, obj))
                else:
                    src.status = SourceStatus.FAILED
                    src.error_code = "INGESTION_INTERRUPTED"
                    src.error_message = (
                        "Document processing was interrupted by a server restart. Please retry."
                    )
                    src.retryable = True
                    src.updated_at = now
                    interrupted.append(self._to_source_record(src, obj))
            await session.commit()
            return interrupted, deleting_ids

    async def list_deleting_source_ids(self) -> list[UUID]:
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(SourceDocument.id).where(
                        SourceDocument.status == SourceStatus.DELETING
                    )
                )
            ).scalars().all()
            return list(rows)

    async def reconcile_orphaned_stored_objects(self) -> list[DeletionResult]:
        async with self._session_factory() as session:
            now = _utcnow()
            objs = (
                await session.execute(
                    select(StoredObject)
                    .where(
                        StoredObject.state.in_(("uploading", "deleting")),
                        StoredObject.ref_count == 0,
                    )
                    .with_for_update()
                )
            ).scalars().all()
            results: list[DeletionResult] = []
            for obj in objs:
                obj.state = "deleting"
                obj.updated_at = now
                results.append(
                    DeletionResult(
                        stored_object_id=obj.id,
                        object_key=obj.object_key,
                        should_delete_remote=True,
                    )
                )
            await session.commit()
            return results

    async def seed_demo_workspace(
        self,
        *,
        workspace_id: UUID,
        workspace_name: str,
        sources: list[DemoSeedSourceSpec],
    ) -> WorkspaceRecord:
        async with self._session_factory() as session:
            now = _utcnow()
            ws = (
                await session.execute(
                    select(Workspace).where(Workspace.id == workspace_id)
                )
            ).scalar_one_or_none()
            if ws is None:
                ws = Workspace(
                    id=workspace_id,
                    owner_id=RESERVED_DEMO_OWNER_ID,
                    name=workspace_name,
                    is_demo=True,
                    created_at=now,
                    updated_at=now,
                )
                session.add(ws)
                await session.flush()
            elif not ws.is_demo or ws.owner_id != RESERVED_DEMO_OWNER_ID:
                raise RuntimeError("Reserved workspace ID is already owned.")
            else:
                ws.name = workspace_name

            for spec in sources:
                obj = (
                    await session.execute(
                        select(StoredObject)
                        .where(StoredObject.sha256 == spec.sha256)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if obj is None:
                    obj = StoredObject(
                        id=uuid.uuid4(),
                        sha256=spec.sha256,
                        object_key=spec.object_key,
                        size_bytes=spec.size_bytes,
                        ref_count=0,
                        state="ready",
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(obj)
                    await session.flush()

                src = (
                    await session.execute(
                        select(SourceDocument).where(SourceDocument.id == spec.source_id)
                    )
                ).scalar_one_or_none()
                if src is not None and (
                    src.workspace_id != workspace_id or src.owner_id != RESERVED_DEMO_OWNER_ID
                    or src.stored_object_id != obj.id
                ):
                    raise RuntimeError("Refusing to overwrite a different demo source.")
                if src is None:
                    src = SourceDocument(
                        id=spec.source_id,
                        workspace_id=workspace_id,
                        owner_id=RESERVED_DEMO_OWNER_ID,
                        stored_object_id=obj.id,
                        filename=spec.filename,
                        doc_type=spec.doc_type,
                        status=SourceStatus.READY,
                        total_pages=spec.total_pages,
                        processed_pages=spec.total_pages,
                        retryable=False,
                        extraction_summary=dict(spec.extraction_summary),
                        created_at=now,
                        updated_at=now,
                        heartbeat_at=now,
                    )
                    session.add(src)
                    obj.ref_count += 1
                    await session.flush()

                await session.execute(delete(Chunk).where(Chunk.source_id == spec.source_id))
                session.add_all(
                    [
                        Chunk(
                            id=uuid.uuid4(),
                            workspace_id=workspace_id,
                            source_id=spec.source_id,
                            owner_id=RESERVED_DEMO_OWNER_ID,
                            ordinal=c.ordinal,
                            text=c.text,
                            section_heading=c.section_heading,
                            content_type=c.content_type,
                            page_start=c.page_start,
                            page_end=c.page_end,
                            page_segments_json=list(c.page_segments_json),
                            extraction_method=c.extraction_method,
                            embedding=c.embedding,
                            content_sha256=c.content_sha256,
                            created_at=now,
                        )
                        for c in spec.chunks
                    ]
                )

            await session.commit()
            src_count, used_bytes = await self._workspace_stats(session, workspace_id)
            return WorkspaceRecord(
                id=ws.id,
                owner_id=ws.owner_id,
                name=ws.name,
                is_demo=ws.is_demo,
                source_count=src_count,
                storage_used_bytes=used_bytes,
                created_at=ws.created_at,
                updated_at=ws.updated_at,
            )
