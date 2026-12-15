from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Text,
    UniqueConstraint,
)
from sqlalchemy import (
    text as sa_text,
)
from sqlalchemy.dialects.postgresql import ARRAY, CHAR, ENUM, JSONB, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class PdfTransferUsage(Base):
    __tablename__ = "pdf_transfer_usage"
    __table_args__ = (CheckConstraint("reserved_bytes >= 0", name="positive_transfer"),)
    month_utc: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    reserved_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SourceStatus(StrEnum):
    PENDING = "pending"
    PARSING = "parsing"
    INDEXING = "indexing"
    READY = "ready"
    FAILED = "failed"
    DELETING = "deleting"


class DocType(StrEnum):
    SYLLABUS = "syllabus"
    NOTES = "notes"
    PYQ = "pyq"
    OTHER = "other"


class ChunkContentType(StrEnum):
    TEXT = "text"
    TABLE = "table"
    FORMULA = "formula"
    MIXED = "mixed"


class ExtractionMethod(StrEnum):
    EMBEDDED = "embedded"
    OCR = "ocr"


class MessageRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"


def _enum_type(enum_cls: type[StrEnum], name: str) -> ENUM:
    return ENUM(
        enum_cls,
        name=name,
        values_callable=lambda obj: [member.value for member in obj],
        create_type=False,
    )


source_status_enum = _enum_type(SourceStatus, "source_status")
doc_type_enum = _enum_type(DocType, "doc_type")
chunk_content_type_enum = _enum_type(ChunkContentType, "chunk_content_type")
extraction_method_enum = _enum_type(ExtractionMethod, "extraction_method")
message_role_enum = _enum_type(MessageRole, "message_role")


class Workspace(Base):
    __tablename__ = "workspaces"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=sa_text("gen_random_uuid()"),
    )
    owner_id: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    is_demo: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa_text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa_text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa_text("now()")
    )

    __table_args__ = (
        CheckConstraint("length(trim(name)) BETWEEN 1 AND 120", name="workspaces_name_len"),
        CheckConstraint(
            "(is_demo AND owner_id = '__demo__') OR (NOT is_demo AND owner_id <> '__demo__')",
            name="workspaces_demo_owner",
        ),
        UniqueConstraint("id", "owner_id", name="uq_workspaces_id_owner_id"),
        Index(
            "ix_workspaces_owner_updated",
            "owner_id",
            sa_text("updated_at DESC"),
            postgresql_where=sa_text("is_demo = false"),
        ),
    )


class StoredObject(Base):
    __tablename__ = "stored_objects"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=sa_text("gen_random_uuid()"),
    )
    sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False, unique=True)
    object_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    ref_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa_text("0")
    )
    state: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa_text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa_text("now()")
    )

    __table_args__ = (
        CheckConstraint("size_bytes > 0", name="stored_objects_size_positive"),
        CheckConstraint("ref_count >= 0", name="stored_objects_ref_count_nonneg"),
        CheckConstraint(
            "state IN ('uploading','ready','deleting','failed')",
            name="stored_objects_state_valid",
        ),
    )


class SourceDocument(Base):
    __tablename__ = "source_documents"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=sa_text("gen_random_uuid()"),
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_id: Mapped[str] = mapped_column(Text, nullable=False)
    stored_object_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("stored_objects.id", ondelete="RESTRICT"),
        nullable=False,
    )
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    doc_type: Mapped[DocType] = mapped_column(
        doc_type_enum,
        nullable=False,
        default=DocType.OTHER,
        server_default=sa_text("'other'::doc_type"),
    )
    status: Mapped[SourceStatus] = mapped_column(
        source_status_enum,
        nullable=False,
        default=SourceStatus.PENDING,
        server_default=sa_text("'pending'::source_status"),
    )
    ingestion_attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=sa_text("1")
    )
    total_pages: Mapped[int | None] = mapped_column(Integer, nullable=True)
    processed_pages: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa_text("0")
    )
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    retryable: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa_text("false")
    )
    extraction_summary: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa_text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa_text("now()")
    )
    heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa_text("now()")
    )

    __table_args__ = (
        CheckConstraint(
            "total_pages IS NULL OR total_pages BETWEEN 1 AND 500",
            name="source_documents_total_pages_range",
        ),
        CheckConstraint("processed_pages >= 0", name="source_documents_processed_pages_nonneg"),
        CheckConstraint("ingestion_attempt >= 1", name="ingestion_attempt_positive"),
        CheckConstraint(
            "total_pages IS NULL OR processed_pages <= total_pages",
            name="source_documents_processed_le_total",
        ),
        UniqueConstraint("id", "workspace_id", "owner_id", name="uq_sources_id_workspace_owner"),
        ForeignKeyConstraint(
            ["workspace_id", "owner_id"],
            ["workspaces.id", "workspaces.owner_id"],
            ondelete="CASCADE",
            name="fk_sources_workspace_owner",
        ),
        Index(
            "ix_sources_workspace_status",
            "workspace_id",
            "status",
            sa_text("created_at DESC"),
        ),
        Index(
            "ix_sources_owner_workspace",
            "owner_id",
            "workspace_id",
            sa_text("created_at DESC"),
        ),
        Index("ix_sources_object", "stored_object_id"),
    )


class Chunk(Base):
    __tablename__ = "chunks"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=sa_text("gen_random_uuid()"),
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    owner_id: Mapped[str] = mapped_column(Text, nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    section_heading: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_type: Mapped[ChunkContentType] = mapped_column(
        chunk_content_type_enum,
        nullable=False,
        default=ChunkContentType.TEXT,
        server_default=sa_text("'text'::chunk_content_type"),
    )
    page_start: Mapped[int] = mapped_column(Integer, nullable=False)
    page_end: Mapped[int] = mapped_column(Integer, nullable=False)
    page_segments_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    extraction_method: Mapped[ExtractionMethod] = mapped_column(
        extraction_method_enum, nullable=False
    )
    embedding: Mapped[list[float] | None] = mapped_column(Vector(768), nullable=True)
    search_tsv: Mapped[Any] = mapped_column(
        TSVECTOR,
        Computed("to_tsvector('english', coalesce(text,''))", persisted=True),
        nullable=True,
    )
    content_sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa_text("now()")
    )

    __table_args__ = (
        CheckConstraint("ordinal >= 0", name="chunks_ordinal_nonneg"),
        CheckConstraint("page_start >= 1", name="chunks_page_start_positive"),
        CheckConstraint("page_end >= page_start", name="chunks_page_end_ge_start"),
        UniqueConstraint("source_id", "ordinal", name="uq_chunks_source_ordinal"),
        ForeignKeyConstraint(
            ["source_id", "workspace_id", "owner_id"],
            ["source_documents.id", "source_documents.workspace_id", "source_documents.owner_id"],
            ondelete="CASCADE",
            name="fk_chunks_source_workspace_owner",
        ),
        Index(
            "ix_chunks_workspace_source_page",
            "workspace_id",
            "source_id",
            "page_start",
            "page_end",
        ),
        Index("ix_chunks_owner_workspace", "owner_id", "workspace_id"),
        Index("ix_chunks_search_tsv", "search_tsv", postgresql_using="gin"),
        Index(
            "ix_chunks_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
            postgresql_where=sa_text("embedding IS NOT NULL"),
        ),
    )


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=sa_text("gen_random_uuid()"),
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    owner_id: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="New conversation",
        server_default=sa_text("'New conversation'"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa_text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa_text("now()")
    )

    __table_args__ = (
        UniqueConstraint("id", "workspace_id", "owner_id", name="uq_conversations_id_ws_owner"),
        ForeignKeyConstraint(
            ["workspace_id", "owner_id"],
            ["workspaces.id", "workspaces.owner_id"],
            ondelete="CASCADE",
            name="fk_conversations_workspace_owner",
        ),
        Index(
            "ix_conversations_owner_workspace_updated",
            "owner_id",
            "workspace_id",
            sa_text("updated_at DESC"),
        ),
    )


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=sa_text("gen_random_uuid()"),
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    owner_id: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[MessageRole] = mapped_column(message_role_enum, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    citations_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=sa_text("'[]'::jsonb")
    )
    retrieval_trace_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=sa_text("'[]'::jsonb")
    )
    abstained: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa_text("false")
    )
    grounding_mode: Mapped[str] = mapped_column(
        Text, nullable=False, default="sources", server_default=sa_text("'sources'")
    )
    web_citations_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=sa_text("'[]'::jsonb")
    )
    original_question: Mapped[str | None] = mapped_column(Text, nullable=True)
    rewritten_question: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa_text("now()")
    )

    __table_args__ = (
        CheckConstraint(
            "grounding_mode IN ('sources','abstained','web_fallback')",
            name="messages_grounding_mode_valid",
        ),
        ForeignKeyConstraint(
            ["conversation_id", "workspace_id", "owner_id"],
            ["conversations.id", "conversations.workspace_id", "conversations.owner_id"],
            ondelete="CASCADE",
            name="fk_messages_conversation_workspace_owner",
        ),
        Index("ix_messages_conversation_created", "conversation_id", "created_at"),
        Index("ix_messages_owner_workspace", "owner_id", "workspace_id"),
    )


class CurriculumAudit(Base):
    __tablename__ = "curriculum_audits"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=sa_text("gen_random_uuid()"),
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    owner_id: Mapped[str] = mapped_column(Text, nullable=False)
    syllabus_source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    comparison_source_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID(as_uuid=True)), nullable=False
    )
    algorithm_version: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="processing", server_default=sa_text("'processing'")
    )
    error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa_text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sa_text("now()")
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('processing','ready','failed')",
            name="curriculum_audits_status_valid",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "owner_id"],
            ["workspaces.id", "workspaces.owner_id"],
            ondelete="CASCADE",
            name="fk_audits_workspace_owner",
        ),
        ForeignKeyConstraint(
            ["syllabus_source_id", "workspace_id", "owner_id"],
            ["source_documents.id", "source_documents.workspace_id", "source_documents.owner_id"],
            ondelete="CASCADE",
            name="fk_audits_syllabus_source_owner",
        ),
        Index(
            "ix_audits_owner_workspace_created",
            "owner_id",
            "workspace_id",
            sa_text("created_at DESC"),
        ),
    )
