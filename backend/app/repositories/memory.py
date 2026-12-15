from __future__ import annotations

import asyncio
import math
import re
import time
import uuid
from collections import Counter
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from app.core.config import RESERVED_DEMO_OWNER_ID, SCHEMA_EMBEDDING_DIMENSIONS
from app.core.errors import AppError
from app.db.models import DocType, MessageRole, SourceStatus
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

_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "been", "by", "for", "from", "has", "have",
    "how", "i", "in", "is", "it", "its", "of", "on", "or", "that", "the", "their", "this",
    "to", "was", "were", "what", "when", "where", "which", "who", "will", "with", "you", "your",
})
_WORD = re.compile(r"[^\W_]+")


def _lexical_terms(text: str) -> list[str]:
    return [word for word in _WORD.findall(text.casefold()) if word not in _STOPWORDS]


def _utcnow() -> datetime:
    return datetime.now(UTC)


class InMemoryPhase1Store:
    """Asyncio-safe in-memory Phase1Store for OFFLINE_DEMO_MODE and fast offline tests."""

    def __init__(self, *, simulated_db_usage_bytes: int = 0) -> None:
        self._pdf_usage: dict[int, int] = {}
        self._lock = asyncio.Lock()
        self._object_cond = asyncio.Condition(self._lock)
        self._workspaces: dict[UUID, dict[str, Any]] = {}
        self._stored_objects: dict[UUID, dict[str, Any]] = {}
        self._objects_by_sha: dict[str, UUID] = {}
        self._sources: dict[UUID, dict[str, Any]] = {}
        self._audits: dict[UUID, CurriculumAuditRecord] = {}
        self._conversations: dict[UUID, ConversationRecord] = {}
        self._messages: dict[UUID, list[MessageRecord]] = {}
        self._chunks: dict[UUID, list[ChunkRecord]] = {}
        self.simulated_db_usage_bytes: int = simulated_db_usage_bytes

    def _compute_workspace_stats(self, workspace_id: UUID) -> tuple[int, int]:
        count = 0
        total_bytes = 0
        for src in self._sources.values():
            if src["workspace_id"] == workspace_id and src["status"] != SourceStatus.DELETING:
                count += 1
                obj = self._stored_objects[src["stored_object_id"]]
                total_bytes += obj["size_bytes"]
        return count, total_bytes

    def _to_workspace_record(self, row: dict[str, Any]) -> WorkspaceRecord:
        source_count, storage_used_bytes = self._compute_workspace_stats(row["id"])
        return WorkspaceRecord(
            id=row["id"],
            owner_id=row["owner_id"],
            name=row["name"],
            is_demo=row["is_demo"],
            source_count=source_count,
            storage_used_bytes=storage_used_bytes,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _to_object_record(row: dict[str, Any]) -> StoredObjectRecord:
        return StoredObjectRecord(
            id=row["id"],
            sha256=row["sha256"],
            object_key=row["object_key"],
            size_bytes=row["size_bytes"],
            ref_count=row["ref_count"],
            state=row["state"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _to_source_record(self, row: dict[str, Any]) -> SourceRecord:
        obj = self._stored_objects[row["stored_object_id"]]
        return SourceRecord(
            id=row["id"],
            workspace_id=row["workspace_id"],
            owner_id=row["owner_id"],
            stored_object_id=row["stored_object_id"],
            filename=row["filename"],
            doc_type=row["doc_type"],
            status=row["status"],
            ingestion_attempt=row["ingestion_attempt"],
            total_pages=row["total_pages"],
            processed_pages=row["processed_pages"],
            size_bytes=obj["size_bytes"],
            object_key=obj["object_key"],
            sha256=obj["sha256"],
            extraction_summary=dict(row["extraction_summary"]),
            error_code=row["error_code"],
            error_message=row["error_message"],
            retryable=row["retryable"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            heartbeat_at=row["heartbeat_at"],
        )

    async def list_owned_workspaces(self, owner_id: str) -> list[WorkspaceRecord]:
        async with self._lock:
            rows = [
                row
                for row in self._workspaces.values()
                if row["owner_id"] == owner_id and not row["is_demo"]
            ]
            rows.sort(key=lambda r: r["updated_at"], reverse=True)
            return [self._to_workspace_record(r) for r in rows]

    async def get_workspace(
        self,
        workspace_id: UUID,
        owner_id: str | None,
        *,
        allow_demo: bool = True,
    ) -> WorkspaceRecord | None:
        async with self._lock:
            row = self._workspaces.get(workspace_id)
            if row is None:
                return None
            if row["is_demo"] and row["owner_id"] == RESERVED_DEMO_OWNER_ID:
                if allow_demo:
                    return self._to_workspace_record(row)
                return None
            if owner_id is not None and row["owner_id"] == owner_id and not row["is_demo"]:
                return self._to_workspace_record(row)
            return None

    async def create_workspace(self, owner_id: str, name: str) -> WorkspaceRecord:
        if owner_id == RESERVED_DEMO_OWNER_ID:
            raise ValueError("Cannot create non-demo workspace for reserved demo owner.")
        cleaned = name.strip()
        if not (1 <= len(cleaned) <= 120):
            raise ValueError("Workspace name must be between 1 and 120 characters.")
        now = _utcnow()
        ws_id = uuid.uuid4()
        row = {
            "id": ws_id,
            "owner_id": owner_id,
            "name": cleaned,
            "is_demo": False,
            "created_at": now,
            "updated_at": now,
        }
        async with self._lock:
            self._workspaces[ws_id] = row
            return self._to_workspace_record(row)

    async def rename_workspace(
        self, workspace_id: UUID, owner_id: str, name: str
    ) -> WorkspaceRecord | None:
        cleaned = name.strip()
        if not (1 <= len(cleaned) <= 120):
            raise ValueError("Workspace name must be between 1 and 120 characters.")
        async with self._lock:
            row = self._workspaces.get(workspace_id)
            if row is None or row["is_demo"] or row["owner_id"] != owner_id:
                return None
            row["name"] = cleaned
            row["updated_at"] = _utcnow()
            return self._to_workspace_record(row)

    async def delete_workspace(
        self, workspace_id: UUID, owner_id: str
    ) -> list[DeletionResult] | None:
        async with self._lock:
            row = self._workspaces.get(workspace_id)
            if row is None or row["is_demo"] or row["owner_id"] != owner_id:
                return None

            source_ids = [
                src_id
                for src_id, src in self._sources.items()
                if src["workspace_id"] == workspace_id and src["owner_id"] == owner_id
            ]
            ref_decrements: dict[UUID, int] = {}
            for src_id in source_ids:
                src = self._sources.pop(src_id)
                self._chunks.pop(src_id, None)
                obj_id = src["stored_object_id"]
                ref_decrements[obj_id] = ref_decrements.get(obj_id, 0) + 1

            for conversation in list(self._conversations.values()):
                if conversation.workspace_id == workspace_id and conversation.owner_id == owner_id:
                    del self._conversations[conversation.id]
                    del self._messages[conversation.id]
            self._delete_audits(workspace_id, owner_id)
            del self._workspaces[workspace_id]

            deletions: list[DeletionResult] = []
            now = _utcnow()
            for obj_id, dec in ref_decrements.items():
                obj = self._stored_objects.get(obj_id)
                if obj is None:
                    continue
                obj["ref_count"] = max(0, obj["ref_count"] - dec)
                obj["updated_at"] = now
                if obj["ref_count"] == 0:
                    obj["state"] = "deleting"
                    deletions.append(
                        DeletionResult(
                            stored_object_id=obj_id,
                            object_key=obj["object_key"],
                            should_delete_remote=True,
                        )
                    )
            self._object_cond.notify_all()
            return deletions

    async def list_curriculum_audits(
        self, workspace_id: UUID, owner_id: str | None, *, allow_demo: bool = True,
    ) -> list[AuditSummaryRecord]:
        workspace = await self.get_workspace(workspace_id, owner_id, allow_demo=allow_demo)
        if workspace is None:
            return []
        async with self._lock:
            audits = sorted(
                (
                    audit for audit in self._audits.values()
                    if (audit.workspace_id, audit.owner_id) == (workspace_id, workspace.owner_id)
                ),
                key=lambda audit: (audit.created_at, audit.id),
                reverse=True,
            )
            return [audit.summary() for audit in audits]

    async def get_curriculum_audit(
        self, workspace_id: UUID, audit_id: UUID, owner_id: str | None, *,
        allow_demo: bool = True,
    ) -> CurriculumAuditRecord | None:
        workspace = await self.get_workspace(workspace_id, owner_id, allow_demo=allow_demo)
        if workspace is None:
            return None
        async with self._lock:
            audit = self._audits.get(audit_id)
            if audit and (audit.workspace_id, audit.owner_id) == (workspace_id, workspace.owner_id):
                return deepcopy(audit)
            return None

    async def create_curriculum_audit(
        self, workspace_id: UUID, owner_id: str, *, syllabus_source_id: UUID,
        comparison_source_ids: Sequence[UUID], algorithm_version: str,
    ) -> CurriculumAuditRecord:
        now = _utcnow()
        comparisons = list(dict.fromkeys(comparison_source_ids))
        async with self._lock:
            workspace = self._workspaces.get(workspace_id)
            if not workspace or workspace["is_demo"] or workspace["owner_id"] != owner_id:
                raise AppError(
                    status_code=404, code="WORKSPACE_NOT_FOUND", message="Workspace was not found.",
                )
            syllabus = self._sources.get(syllabus_source_id)
            if (
                not syllabus or (syllabus["workspace_id"], syllabus["owner_id"]) != (
                    workspace_id, owner_id,
                )
                or syllabus["status"] != SourceStatus.READY
                or syllabus["doc_type"] != DocType.SYLLABUS
            ):
                raise AppError(
                    status_code=422, code="INVALID_SYLLABUS_SOURCE",
                    message="Select a ready syllabus source.",
                )
            if not comparisons or any(
                (comp := self._sources.get(cid)) is None
                or (comp["workspace_id"], comp["owner_id"]) != (workspace_id, owner_id)
                or comp["status"] != SourceStatus.READY
                or comp["doc_type"] not in (DocType.NOTES, DocType.PYQ)
                for cid in comparisons
            ):
                raise AppError(
                    status_code=422, code="INVALID_COMPARISON_SOURCES",
                    message="Select one or more ready lecture notes or PYQ sources.",
                )
            audit = CurriculumAuditRecord(
                uuid.uuid4(), workspace_id, owner_id, syllabus_source_id,
                comparisons, algorithm_version, "processing", {"topics": []},
                None, None, now, now,
            )
            self._audits[audit.id] = audit
            return deepcopy(audit)

    async def touch_curriculum_audit(
        self, audit_id: UUID, workspace_id: UUID, owner_id: str,
    ) -> bool:
        async with self._lock:
            audit = self._audits.get(audit_id)
            if (
                owner_id == RESERVED_DEMO_OWNER_ID
                or audit is None
                or (audit.workspace_id, audit.owner_id) != (workspace_id, owner_id)
                or audit.status != "processing"
            ):
                return False
            self._audits[audit_id] = replace(audit, updated_at=_utcnow())
            return True

    async def reconcile_stale_audits(
        self, stale_before: datetime,
    ) -> list[CurriculumAuditRecord]:
        async with self._lock:
            now = _utcnow()
            updated: list[CurriculumAuditRecord] = []
            for audit_id, audit in list(self._audits.items()):
                if (
                    audit.status == "processing"
                    and audit.owner_id != RESERVED_DEMO_OWNER_ID
                    and audit.updated_at < stale_before
                ):
                    failed = replace(
                        audit,
                        status="failed",
                        result_json={"topics": []},
                        updated_at=now,
                        error_code=AUDIT_STALE_TIMEOUT_CODE,
                        error_message=AUDIT_STALE_TIMEOUT_MESSAGE,
                    )
                    self._audits[audit_id] = failed
                    updated.append(deepcopy(failed))
            return updated

    async def update_curriculum_audit(
        self, audit_id: UUID, workspace_id: UUID, owner_id: str, *, status: AuditStatus,
        result_json: dict[str, Any] | None = None, error_code: str | None = None,
        error_message: str | None = None,
    ) -> CurriculumAuditRecord | None:
        async with self._lock:
            audit = self._audits.get(audit_id)
            if (
                owner_id == RESERVED_DEMO_OWNER_ID or audit is None
                or (audit.workspace_id, audit.owner_id) != (workspace_id, owner_id)
                or audit.status != "processing"
            ):
                return None
            updated = replace(
                audit, status=status, updated_at=_utcnow(), error_code=error_code,
                error_message=error_message,
                result_json=deepcopy(result_json) if result_json is not None else audit.result_json,
            )
            self._audits[audit_id] = updated
            return deepcopy(updated)

    async def seed_demo_audit(
        self, *, audit_id: UUID, workspace_id: UUID, syllabus_source_id: UUID,
        comparison_source_ids: Sequence[UUID], algorithm_version: str,
        result_json: dict[str, Any],
    ) -> None:
        scope = (workspace_id, RESERVED_DEMO_OWNER_ID)
        async with self._lock:
            workspace = self._workspaces.get(workspace_id)
            if not workspace or not workspace["is_demo"] or workspace["owner_id"] != scope[1]:
                return
            for source_id in [syllabus_source_id, *comparison_source_ids]:
                source = self._sources.get(source_id)
                if not source or (source["workspace_id"], source["owner_id"]) != scope:
                    return
            old = self._audits.get(audit_id)
            if old and (old.workspace_id, old.owner_id) != scope:
                return
            now = _utcnow()
            self._audits[audit_id] = CurriculumAuditRecord(
                audit_id, *scope, syllabus_source_id, list(comparison_source_ids),
                algorithm_version, "ready", deepcopy(result_json),
                None, None, old.created_at if old else now, now,
            )

    def _delete_audits(
        self, workspace_id: UUID, owner_id: str, *, syllabus_source_id: UUID | None = None,
    ) -> None:
        for audit in list(self._audits.values()):
            if (audit.workspace_id, audit.owner_id) == (workspace_id, owner_id) and (
                syllabus_source_id is None or audit.syllabus_source_id == syllabus_source_id
            ):
                del self._audits[audit.id]

    async def list_conversations(
        self, workspace_id: UUID, owner_id: str
    ) -> list[ConversationRecord]:
        async with self._lock:
            records = [
                row for row in self._conversations.values()
                if row.workspace_id == workspace_id and row.owner_id == owner_id
            ]
            return sorted(records, key=lambda row: (row.updated_at, row.id), reverse=True)

    def _new_conversation(
        self, workspace_id: UUID, owner_id: str, conversation_id: UUID, title: str | None
    ) -> ConversationRecord:
        ws = self._workspaces.get(workspace_id)
        require_conversation_workspace(
            exists=ws is not None and ws["owner_id"] == owner_id,
            is_demo=ws is not None and ws["is_demo"],
        )
        now = _utcnow()
        return ConversationRecord(
            conversation_id, workspace_id, owner_id, conversation_title(title), now, now
        )

    async def create_conversation(
        self, workspace_id: UUID, owner_id: str, title: str | None
    ) -> ConversationRecord:
        async with self._lock:
            row = self._new_conversation(workspace_id, owner_id, uuid.uuid4(), title)
            self._conversations[row.id] = row
            self._messages[row.id] = []
            return row

    def _owned_conversation(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str
    ) -> ConversationRecord | None:
        row = self._conversations.get(conversation_id)
        if row and row.workspace_id == workspace_id and row.owner_id == owner_id:
            return row
        return None

    async def get_conversation(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str
    ) -> ConversationRecord | None:
        async with self._lock:
            return self._owned_conversation(workspace_id, conversation_id, owner_id)

    async def delete_conversation(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str
    ) -> bool:
        async with self._lock:
            if self._owned_conversation(workspace_id, conversation_id, owner_id) is None:
                return False
            del self._messages[conversation_id]
            del self._conversations[conversation_id]
            return True

    async def list_messages(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str,
        *, limit: int = 50, before: datetime | str | None = None,
    ) -> MessagesPageRecord:
        cursor = parse_message_cursor(before)
        async with self._lock:
            if self._owned_conversation(workspace_id, conversation_id, owner_id) is None:
                raise conversation_not_found()
            ordered = sorted(
                self._messages[conversation_id],
                key=lambda row: (row.created_at, row.id),
            )
            if cursor is not None:
                cursor_ts, cursor_id = cursor
                if cursor_id is not None:
                    matching = [
                        row for row in ordered if (row.created_at, row.id) < (cursor_ts, cursor_id)
                    ]
                else:
                    matching = [row for row in ordered if row.created_at < cursor_ts]
            else:
                matching = ordered
            page = matching[-limit:]
            next_before = (
                format_message_cursor(page[0].created_at, page[0].id)
                if len(matching) > limit and page
                else None
            )
            return MessagesPageRecord(deepcopy(page), next_before)

    async def get_recent_history(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str, *, max_turns: int
    ) -> list[MessageRecord]:
        async with self._lock:
            if max_turns and self._owned_conversation(workspace_id, conversation_id, owner_id):
                ordered = sorted(
                    self._messages[conversation_id],
                    key=lambda row: (row.created_at, row.id),
                )
                rows_desc = list(reversed(ordered[-((max_turns + 1) * 4) :]))
                return deepcopy(take_recent_turns_desc(rows_desc, max_turns))
            return []

    async def append_qa_turn(
        self, workspace_id: UUID, conversation_id: UUID, owner_id: str, *,
        user_content: str, assistant_content: str, citations_json: list[dict[str, Any]],
        retrieval_trace_json: list[dict[str, Any]], abstained: bool,
        original_question: str, rewritten_question: str,
        new_conversation_title: str | None = None,
        grounding_mode: str = "sources",
        web_citations_json: Sequence[dict[str, Any]] = (),
    ) -> tuple[MessageRecord, MessageRecord]:
        async with self._lock:
            if new_conversation_title is not None and conversation_id not in self._conversations:
                row = self._new_conversation(
                    workspace_id, owner_id, conversation_id, new_conversation_title
                )
            else:
                row = self._owned_conversation(workspace_id, conversation_id, owner_id)
                if row is None:
                    raise conversation_not_found()

            step = timedelta(microseconds=1)
            user_time = max(_utcnow(), row.updated_at + step)
            assistant_time = user_time + step
            user = MessageRecord(
                uuid.uuid4(), conversation_id, workspace_id, owner_id, MessageRole.USER,
                user_content, [], [], False, original_question, rewritten_question, user_time,
                "sources", [],
            )
            assistant = MessageRecord(
                uuid.uuid4(), conversation_id, workspace_id, owner_id, MessageRole.ASSISTANT,
                assistant_content, deepcopy(citations_json), deepcopy(retrieval_trace_json),
                abstained, None, None, assistant_time,
                grounding_mode, deepcopy(list(web_citations_json)),
            )
            self._conversations[conversation_id] = replace(row, updated_at=assistant_time)
            self._messages.setdefault(conversation_id, []).extend((user, assistant))
            return deepcopy(user), deepcopy(assistant)

    async def delete_user_message(
        self, workspace_id: UUID, conversation_id: UUID, message_id: UUID, owner_id: str
    ) -> None:
        async with self._lock:
            rows = (
                self._messages[conversation_id]
                if self._owned_conversation(workspace_id, conversation_id, owner_id)
                else []
            )
            message = next((row for row in rows if row.id == message_id), None)
            require_user_message(message.role if message is not None else None)
            if message is not None:
                rows.remove(message)

    async def get_user_quota_usage(self, owner_id: str) -> UserQuotaSnapshot:
        async with self._lock:
            active_sources = 0
            logical_bytes = 0
            for src in self._sources.values():
                if src["owner_id"] == owner_id and src["status"] != SourceStatus.DELETING:
                    active_sources += 1
                    obj = self._stored_objects[src["stored_object_id"]]
                    logical_bytes += obj["size_bytes"]
            return UserQuotaSnapshot(
                active_sources=active_sources,
                logical_storage_bytes=logical_bytes,
            )

    async def get_global_object_storage_bytes(self) -> int:
        async with self._lock:
            return sum(
                obj["size_bytes"]
                for obj in self._stored_objects.values()
                if obj["state"] in ("ready", "uploading", "deleting")
            )

    async def reserve_pdf_transfer(self, month: int, size: int, limit: int) -> bool:
        async with self._lock:
            used = self._pdf_usage.get(month, 0)
            if used + size > limit:
                return False
            self._pdf_usage[month] = used + size
            return True

    async def get_global_db_usage_bytes(self) -> int:
        return self.simulated_db_usage_bytes

    async def acquire_or_create_stored_object(
        self,
        *,
        sha256: str,
        size_bytes: int,
        object_key: str,
    ) -> AcquiredObjectResult:
        deadline = time.monotonic() + 30.0
        async with self._lock:
            while True:
                obj_id = self._objects_by_sha.get(sha256)
                if obj_id is None:
                    now = _utcnow()
                    new_id = uuid.uuid4()
                    row = {
                        "id": new_id,
                        "sha256": sha256,
                        "object_key": object_key,
                        "size_bytes": size_bytes,
                        "ref_count": 0,
                        "state": "uploading",
                        "created_at": now,
                        "updated_at": now,
                    }
                    self._stored_objects[new_id] = row
                    self._objects_by_sha[sha256] = new_id
                    return AcquiredObjectResult(
                        stored_object=self._to_object_record(row),
                        already_existed=False,
                    )

                existing = self._stored_objects[obj_id]
                state = existing["state"]
                if state == "ready":
                    existing["ref_count"] += 1
                    existing["updated_at"] = _utcnow()
                    return AcquiredObjectResult(
                        stored_object=self._to_object_record(existing),
                        already_existed=True,
                    )
                if state == "failed":
                    existing["state"] = "uploading"
                    existing["size_bytes"] = size_bytes
                    existing["object_key"] = object_key
                    existing["ref_count"] = 0
                    existing["updated_at"] = _utcnow()
                    return AcquiredObjectResult(
                        stored_object=self._to_object_record(existing),
                        already_existed=False,
                    )

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AppError(
                        status_code=503,
                        code="OBJECT_BUSY",
                        message="Concurrent object operation timed out. Please retry.",
                        retryable=True,
                    )
                await asyncio.wait_for(self._object_cond.wait(), timeout=remaining)

    async def mark_stored_object_ready_and_create_source(
        self,
        *,
        stored_object_id: UUID,
        workspace_id: UUID,
        owner_id: str,
        filename: str,
        doc_type: DocType,
    ) -> SourceRecord:
        async with self._lock:
            obj = self._stored_objects.get(stored_object_id)
            ws = self._workspaces.get(workspace_id)
            if obj is None or ws is None or ws["owner_id"] != owner_id or ws["is_demo"]:
                raise AppError(
                    status_code=404,
                    code="WORKSPACE_NOT_FOUND",
                    message="Workspace was not found.",
                )
            now = _utcnow()
            obj["state"] = "ready"
            obj["ref_count"] += 1
            obj["updated_at"] = now

            src_id = uuid.uuid4()
            src_row = {
                "id": src_id,
                "workspace_id": workspace_id,
                "owner_id": owner_id,
                "stored_object_id": stored_object_id,
                "filename": filename,
                "doc_type": doc_type,
                "status": SourceStatus.PENDING,
                "ingestion_attempt": 1,
                "total_pages": None,
                "processed_pages": 0,
                "error_code": None,
                "error_message": None,
                "retryable": False,
                "extraction_summary": {},
                "created_at": now,
                "updated_at": now,
                "heartbeat_at": now,
            }
            self._sources[src_id] = src_row
            ws["updated_at"] = now
            self._object_cond.notify_all()
            return self._to_source_record(src_row)

    async def create_source_for_existing_object(
        self,
        *,
        stored_object_id: UUID,
        workspace_id: UUID,
        owner_id: str,
        filename: str,
        doc_type: DocType,
    ) -> SourceRecord:
        async with self._lock:
            obj = self._stored_objects.get(stored_object_id)
            ws = self._workspaces.get(workspace_id)
            if obj is None or ws is None or ws["owner_id"] != owner_id or ws["is_demo"]:
                raise AppError(
                    status_code=404,
                    code="WORKSPACE_NOT_FOUND",
                    message="Workspace was not found.",
                )
            now = _utcnow()
            src_id = uuid.uuid4()
            src_row = {
                "id": src_id,
                "workspace_id": workspace_id,
                "owner_id": owner_id,
                "stored_object_id": stored_object_id,
                "filename": filename,
                "doc_type": doc_type,
                "status": SourceStatus.PENDING,
                "ingestion_attempt": 1,
                "total_pages": None,
                "processed_pages": 0,
                "error_code": None,
                "error_message": None,
                "retryable": False,
                "extraction_summary": {},
                "created_at": now,
                "updated_at": now,
                "heartbeat_at": now,
            }
            self._sources[src_id] = src_row
            ws["updated_at"] = now
            return self._to_source_record(src_row)

    async def rollback_failed_upload(self, stored_object_id: UUID) -> None:
        async with self._lock:
            obj = self._stored_objects.get(stored_object_id)
            if obj is not None:
                if obj["ref_count"] == 0:
                    self._objects_by_sha.pop(obj["sha256"], None)
                    del self._stored_objects[stored_object_id]
                else:
                    obj["state"] = "failed"
                    obj["updated_at"] = _utcnow()
            self._object_cond.notify_all()

    async def release_unused_object_ref(
        self, stored_object_id: UUID
    ) -> DeletionResult | None:
        async with self._lock:
            obj = self._stored_objects.get(stored_object_id)
            if obj is None:
                return None
            obj["ref_count"] = max(0, obj["ref_count"] - 1)
            obj["updated_at"] = _utcnow()
            if obj["ref_count"] == 0:
                obj["state"] = "deleting"
                self._object_cond.notify_all()
                return DeletionResult(
                    stored_object_id=stored_object_id,
                    object_key=obj["object_key"],
                    should_delete_remote=True,
                )
            return DeletionResult(
                stored_object_id=stored_object_id,
                object_key=obj["object_key"],
                should_delete_remote=False,
            )

    async def delete_stored_object_row(self, stored_object_id: UUID) -> None:
        async with self._lock:
            obj = self._stored_objects.get(stored_object_id)
            if obj is not None and obj["ref_count"] == 0:
                self._objects_by_sha.pop(obj["sha256"], None)
                del self._stored_objects[stored_object_id]
            self._object_cond.notify_all()

    async def get_stored_object(self, stored_object_id: UUID) -> StoredObjectRecord | None:
        async with self._lock:
            obj = self._stored_objects.get(stored_object_id)
            return self._to_object_record(obj) if obj else None

    async def list_sources(
        self,
        workspace_id: UUID,
        owner_id: str | None,
        *,
        allow_demo: bool = True,
    ) -> list[SourceRecord]:
        async with self._lock:
            ws = self._workspaces.get(workspace_id)
            if ws is None:
                return []
            if ws["is_demo"] and ws["owner_id"] == RESERVED_DEMO_OWNER_ID:
                if not allow_demo:
                    return []
                effective_owner = RESERVED_DEMO_OWNER_ID
            elif owner_id is not None and ws["owner_id"] == owner_id and not ws["is_demo"]:
                effective_owner = owner_id
            else:
                return []

            rows = [
                src
                for src in self._sources.values()
                if src["workspace_id"] == workspace_id and src["owner_id"] == effective_owner
            ]
            rows.sort(key=lambda r: r["created_at"], reverse=True)
            return [self._to_source_record(r) for r in rows]

    async def get_source(
        self,
        workspace_id: UUID,
        source_id: UUID,
        owner_id: str | None,
        *,
        allow_demo: bool = True,
    ) -> SourceRecord | None:
        async with self._lock:
            ws = self._workspaces.get(workspace_id)
            if ws is None:
                return None
            if ws["is_demo"] and ws["owner_id"] == RESERVED_DEMO_OWNER_ID:
                if not allow_demo:
                    return None
                effective_owner = RESERVED_DEMO_OWNER_ID
            elif owner_id is not None and ws["owner_id"] == owner_id and not ws["is_demo"]:
                effective_owner = owner_id
            else:
                return None

            src = self._sources.get(source_id)
            if (
                src is None
                or src["workspace_id"] != workspace_id
                or src["owner_id"] != effective_owner
            ):
                return None
            return self._to_source_record(src)

    async def get_source_by_id(self, source_id: UUID) -> SourceRecord | None:
        async with self._lock:
            src = self._sources.get(source_id)
            return self._to_source_record(src) if src else None

    def _source_for_attempt(
        self,
        source_id: UUID,
        expected_attempt: int,
        *,
        expected_status: SourceStatus | None = None,
        workspace_id: UUID | None = None,
        owner_id: str | None = None,
    ) -> dict[str, Any]:
        source = self._sources.get(source_id)
        if (
            source is None
            or source["status"] == SourceStatus.DELETING
            or source["ingestion_attempt"] != expected_attempt
            or (expected_status is not None and source["status"] != expected_status)
            or (workspace_id is not None and source["workspace_id"] != workspace_id)
            or (owner_id is not None and source["owner_id"] != owner_id)
        ):
            raise SourceAbortedError()
        return source

    def _scoped_chunks(self, source_id: UUID, workspace_id: UUID, owner_id: str) -> list[ChunkRecord]:
        return [
            chunk for chunk in self._chunks.get(source_id, [])
            if chunk.source_id == source_id and chunk.workspace_id == workspace_id
            and chunk.owner_id == owner_id
        ]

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
        async with self._lock:
            src = self._source_for_attempt(
                source_id, expected_attempt, expected_status=expected_status
            )
            if start_new_attempt:
                src["ingestion_attempt"] += 1
            now = _utcnow()
            if status is not None:
                src["status"] = status
            if total_pages is not None:
                src["total_pages"] = total_pages
            if processed_pages is not None:
                src["processed_pages"] = processed_pages
            if extraction_summary is not None:
                src["extraction_summary"] = dict(extraction_summary)
            if clear_error:
                src["error_code"] = None
                src["error_message"] = None
            else:
                if error_code is not None:
                    src["error_code"] = error_code
                if error_message is not None:
                    src["error_message"] = error_message
            if retryable is not None:
                src["retryable"] = retryable
            src["updated_at"] = now
            if touch_heartbeat:
                src["heartbeat_at"] = now
            return self._to_source_record(src)

    async def reset_source_for_retry(
        self,
        workspace_id: UUID,
        source_id: UUID,
        owner_id: str,
    ) -> SourceRecord | None:
        async with self._lock:
            src = self._sources.get(source_id)
            if (
                src is None
                or src["workspace_id"] != workspace_id
                or src["owner_id"] != owner_id
            ):
                return None
            if src["status"] != SourceStatus.FAILED or not src["retryable"]:
                raise AppError(
                    status_code=409,
                    code="SOURCE_NOT_RETRYABLE",
                    message="Only retryable failed sources can be retried.",
                )
            now = _utcnow()
            src["status"] = SourceStatus.PENDING
            src["ingestion_attempt"] += 1
            src["total_pages"] = None
            src["processed_pages"] = 0
            src["extraction_summary"] = {}
            src["error_code"] = None
            src["error_message"] = None
            src["retryable"] = False
            src["updated_at"] = now
            src["heartbeat_at"] = now
            return self._to_source_record(src)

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
        async with self._lock:
            self._source_for_attempt(
                source_id, expected_attempt, expected_status=expected_status,
                workspace_id=workspace_id, owner_id=owner_id,
            )
            now = _utcnow()
            records = [
                ChunkRecord(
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
                    content_sha256=c.content_sha256,
                    created_at=now,
                    embedding=list(c.embedding) if c.embedding is not None else None,
                )
                for c in chunks
            ]
            self._chunks[source_id] = records
            return list(records)

    async def delete_source_chunks(
        self,
        source_id: UUID,
        workspace_id: UUID,
        owner_id: str,
        *,
        expected_attempt: int,
        expected_status: SourceStatus,
    ) -> None:
        async with self._lock:
            self._source_for_attempt(
                source_id, expected_attempt, expected_status=expected_status,
                workspace_id=workspace_id, owner_id=owner_id,
            )
            self._chunks.pop(source_id, None)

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
        async with self._lock:
            return list(self._chunks.get(source_id, []))

    async def list_chunks_for_indexing(
        self, source_id: UUID, workspace_id: UUID, owner_id: str
    ) -> list[ChunkRecord]:
        async with self._lock:
            return sorted(
                self._scoped_chunks(source_id, workspace_id, owner_id),
                key=lambda chunk: chunk.ordinal,
            )

    async def update_chunk_embeddings(
        self,
        source_id: UUID,
        workspace_id: UUID,
        owner_id: str,
        embeddings: list[tuple[UUID, list[float]]],
        *,
        expected_attempt: int,
    ) -> int:
        async with self._lock:
            self._source_for_attempt(
                source_id, expected_attempt, expected_status=SourceStatus.INDEXING,
                workspace_id=workspace_id, owner_id=owner_id,
            )
            vectors = dict(embeddings)
            updates = {
                chunk.id: replace(chunk, embedding=list(vectors[chunk.id]))
                for chunk in self._scoped_chunks(source_id, workspace_id, owner_id)
                if chunk.id in vectors
            }
            self._chunks[source_id] = [
                updates.get(chunk.id, chunk) for chunk in self._chunks.get(source_id, [])
            ]
            return len(updates)

    async def count_unembedded_chunks(
        self, source_id: UUID, workspace_id: UUID, owner_id: str
    ) -> int:
        async with self._lock:
            return sum(
                chunk.embedding is None or len(chunk.embedding) != SCHEMA_EMBEDDING_DIMENSIONS
                for chunk in self._scoped_chunks(source_id, workspace_id, owner_id)
            )

    async def resolve_ready_source_ids(
        self,
        workspace_id: UUID,
        owner_id: str | None,
        selected_source_ids: Sequence[UUID] | None,
        *,
        allow_demo: bool = True,
    ) -> list[UUID]:
        if await self.get_workspace(workspace_id, owner_id, allow_demo=allow_demo) is None:
            raise AppError(
                status_code=404, code="WORKSPACE_NOT_FOUND", message="Workspace was not found."
            )
        sources = await self.list_sources(workspace_id, owner_id, allow_demo=allow_demo)
        statuses = sorted((source.id, source.status) for source in sources)
        return filter_ready_source_selection(statuses, selected_source_ids)

    async def _ready_chunks(
        self,
        workspace_id: UUID,
        owner_id: str | None,
        source_ids: Sequence[UUID],
        *,
        allow_demo: bool,
    ) -> list[tuple[ChunkRecord, str]]:
        if not source_ids:
            return []
        workspace = await self.get_workspace(workspace_id, owner_id, allow_demo=allow_demo)
        if workspace is None:
            return []
        async with self._lock:
            return [
                (chunk, source["filename"])
                for source_id in dict.fromkeys(source_ids)
                if (source := self._sources.get(source_id)) is not None
                and source["workspace_id"] == workspace_id
                and source["owner_id"] == workspace.owner_id
                and source["status"] == SourceStatus.READY
                for chunk in self._chunks.get(source_id, [])
                if chunk.workspace_id == workspace_id and chunk.owner_id == workspace.owner_id
            ]

    @staticmethod
    def _rank_candidates(
        scored: list[tuple[float, ChunkRecord, str]], limit: int
    ) -> list[ChunkCandidate]:
        scored.sort(key=lambda row: (-row[0], str(row[1].id)))
        return [
            ChunkCandidate(
                chunk_id=chunk.id,
                source_id=chunk.source_id,
                source_name=source_name,
                workspace_id=chunk.workspace_id,
                owner_id=chunk.owner_id,
                ordinal=chunk.ordinal,
                text=chunk.text,
                section_heading=chunk.section_heading,
                content_type=chunk.content_type,
                page_start=chunk.page_start,
                page_end=chunk.page_end,
                page_segments_json=chunk.page_segments_json,
                extraction_method=chunk.extraction_method,
                rank=rank,
                raw_score=score,
            )
            for rank, (score, chunk, source_name) in enumerate(scored[:limit], 1)
        ]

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
        if limit <= 0:
            return []
        chunks = await self._ready_chunks(workspace_id, owner_id, source_ids, allow_demo=allow_demo)
        scored = [
            (sum(a * b for a, b in zip(query_embedding, chunk.embedding, strict=True)), chunk, name)
            for chunk, name in chunks
            if chunk.embedding is not None
        ]
        return self._rank_candidates(scored, limit)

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
        query_terms = set(_lexical_terms(query_text))
        if not query_terms or limit <= 0:
            return []
        chunks = await self._ready_chunks(workspace_id, owner_id, source_ids, allow_demo=allow_demo)
        term_counts = [Counter(_lexical_terms(chunk.text)) for chunk, _ in chunks]
        document_frequency = Counter(
            term for counts in term_counts for term in query_terms.intersection(counts)
        )
        weights = {
            term: math.log1p(len(chunks) / count)
            for term, count in sorted(document_frequency.items())
        }
        scored = [
            (score, chunk, name)
            for (chunk, name), counts in zip(chunks, term_counts, strict=True)
            if (score := sum(counts[term] * weight for term, weight in weights.items())) > 0
        ]
        return self._rank_candidates(scored, limit)

    async def mark_source_deleting(
        self,
        workspace_id: UUID,
        source_id: UUID,
        owner_id: str,
    ) -> SourceRecord | None:
        async with self._lock:
            src = self._sources.get(source_id)
            if (
                src is None
                or src["workspace_id"] != workspace_id
                or src["owner_id"] != owner_id
            ):
                return None
            if src["status"] != SourceStatus.DELETING:
                now = _utcnow()
                src["status"] = SourceStatus.DELETING
                src["updated_at"] = now
                src["heartbeat_at"] = now
            return self._to_source_record(src)

    async def finalize_source_deletion(self, source_id: UUID) -> DeletionResult | None:
        async with self._lock:
            src = self._sources.pop(source_id, None)
            self._chunks.pop(source_id, None)
            if src is None:
                return None
            self._delete_audits(src["workspace_id"], src["owner_id"], syllabus_source_id=source_id)
            obj_id = src["stored_object_id"]
            obj = self._stored_objects.get(obj_id)
            if obj is None:
                return None
            obj["ref_count"] = max(0, obj["ref_count"] - 1)
            obj["updated_at"] = _utcnow()
            should_delete = obj["ref_count"] == 0
            if should_delete:
                obj["state"] = "deleting"
            self._object_cond.notify_all()
            return DeletionResult(
                stored_object_id=obj_id,
                object_key=obj["object_key"],
                should_delete_remote=should_delete,
            )

    async def reconcile_stale_sources(
        self,
        stale_before: datetime,
    ) -> list[SourceRecord]:
        async with self._lock:
            now = _utcnow()
            updated: list[SourceRecord] = []
            for src in self._sources.values():
                if (
                    src["status"] in (SourceStatus.PARSING, SourceStatus.INDEXING)
                    and src["heartbeat_at"] < stale_before
                ):
                    src["status"] = SourceStatus.FAILED
                    src["error_code"] = "INGESTION_STALE_TIMEOUT"
                    src["error_message"] = (
                        "Document processing stalled without progress. Please retry."
                    )
                    src["retryable"] = True
                    src["updated_at"] = now
                    updated.append(self._to_source_record(src))
            return updated

    async def reconcile_interrupted_on_startup(
        self,
    ) -> tuple[list[SourceRecord], list[UUID]]:
        async with self._lock:
            now = _utcnow()
            interrupted: list[SourceRecord] = []
            deleting_ids: list[UUID] = []
            for src in self._sources.values():
                if src["status"] in (
                    SourceStatus.PENDING,
                    SourceStatus.PARSING,
                    SourceStatus.INDEXING,
                ):
                    src["status"] = SourceStatus.FAILED
                    src["error_code"] = "INGESTION_INTERRUPTED"
                    src["error_message"] = (
                        "Document processing was interrupted by a server restart. Please retry."
                    )
                    src["retryable"] = True
                    src["updated_at"] = now
                    interrupted.append(self._to_source_record(src))
                elif src["status"] == SourceStatus.READY and any(
                    chunk.embedding is None for chunk in self._chunks.get(src["id"], [])
                ):
                    src["status"] = SourceStatus.FAILED
                    src["error_code"] = REINDEX_REQUIRED_CODE
                    is_demo = src["owner_id"] == RESERVED_DEMO_OWNER_ID
                    src["error_message"] = (
                        DEMO_REINDEX_REQUIRED_MESSAGE if is_demo else REINDEX_REQUIRED_MESSAGE
                    )
                    src["retryable"] = not is_demo
                    src["updated_at"] = now
                    interrupted.append(self._to_source_record(src))
                elif src["status"] == SourceStatus.DELETING:
                    deleting_ids.append(src["id"])
            return interrupted, deleting_ids

    async def list_deleting_source_ids(self) -> list[UUID]:
        async with self._lock:
            return [
                src["id"]
                for src in self._sources.values()
                if src["status"] == SourceStatus.DELETING
            ]

    async def reconcile_orphaned_stored_objects(self) -> list[DeletionResult]:
        async with self._lock:
            now = _utcnow()
            results: list[DeletionResult] = []
            for obj in self._stored_objects.values():
                if obj["state"] in ("uploading", "deleting") and obj["ref_count"] == 0:
                    obj["state"] = "deleting"
                    obj["updated_at"] = now
                    results.append(
                        DeletionResult(
                            stored_object_id=obj["id"],
                            object_key=obj["object_key"],
                            should_delete_remote=True,
                        )
                    )
            if results:
                self._object_cond.notify_all()
            return results

    async def seed_demo_workspace(
        self,
        *,
        workspace_id: UUID,
        workspace_name: str,
        sources: list[DemoSeedSourceSpec],
    ) -> WorkspaceRecord:
        async with self._lock:
            now = _utcnow()
            if workspace_id not in self._workspaces:
                self._workspaces[workspace_id] = {
                    "id": workspace_id,
                    "owner_id": RESERVED_DEMO_OWNER_ID,
                    "name": workspace_name,
                    "is_demo": True,
                    "created_at": now,
                    "updated_at": now,
                }
            else:
                self._workspaces[workspace_id]["name"] = workspace_name

            for spec in sources:
                existing_obj_id = self._objects_by_sha.get(spec.sha256)
                if existing_obj_id is None:
                    obj_id = uuid.uuid4()
                    self._stored_objects[obj_id] = {
                        "id": obj_id,
                        "sha256": spec.sha256,
                        "object_key": spec.object_key,
                        "size_bytes": spec.size_bytes,
                        "ref_count": 0,
                        "state": "ready",
                        "created_at": now,
                        "updated_at": now,
                    }
                    self._objects_by_sha[spec.sha256] = obj_id
                else:
                    obj_id = existing_obj_id
                    self._stored_objects[obj_id]["state"] = "ready"

                if spec.source_id not in self._sources:
                    self._sources[spec.source_id] = {
                        "id": spec.source_id,
                        "workspace_id": workspace_id,
                        "owner_id": RESERVED_DEMO_OWNER_ID,
                        "stored_object_id": obj_id,
                        "filename": spec.filename,
                        "doc_type": spec.doc_type,
                        "status": SourceStatus.READY,
                        "ingestion_attempt": 1,
                        "total_pages": spec.total_pages,
                        "processed_pages": spec.total_pages,
                        "error_code": None,
                        "error_message": None,
                        "retryable": False,
                        "extraction_summary": dict(spec.extraction_summary),
                        "created_at": now,
                        "updated_at": now,
                        "heartbeat_at": now,
                    }
                    self._stored_objects[obj_id]["ref_count"] += 1

                self._chunks[spec.source_id] = [
                    ChunkRecord(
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
                        content_sha256=c.content_sha256,
                        created_at=now,
                        embedding=list(c.embedding) if c.embedding is not None else None,
                    )
                    for c in spec.chunks
                ]

            return self._to_workspace_record(self._workspaces[workspace_id])
