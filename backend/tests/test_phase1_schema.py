from __future__ import annotations

import itertools
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects.postgresql import TSVECTOR

from alembic import command
from app.db import models
from app.db.base import Base


def test_phase1_metadata_defines_exact_tables_enums_and_indexes() -> None:
    expected_tables = {
        "workspaces",
        "stored_objects",
        "source_documents",
        "chunks",
        "conversations",
        "messages",
        "curriculum_audits",
    }
    assert expected_tables.issubset(set(Base.metadata.tables.keys()))

    attempt = models.SourceDocument.__table__.c.ingestion_attempt
    assert not attempt.nullable
    assert str(attempt.server_default.arg) == "1"

    messages_table = Base.metadata.tables["messages"]
    assert "grounding_mode" in messages_table.c
    assert "web_citations_json" in messages_table.c

    chunks_table = Base.metadata.tables["chunks"]
    assert isinstance(chunks_table.c.embedding.type, Vector)
    assert chunks_table.c.embedding.type.dim == 768
    assert isinstance(chunks_table.c.search_tsv.type, TSVECTOR)
    assert chunks_table.c.search_tsv.computed is not None
    assert chunks_table.c.search_tsv.computed.persisted is True

    # Verify all 12 required index names from CONTRACTS.md Section 1
    all_index_names = {
        idx.name
        for table in Base.metadata.tables.values()
        for idx in table.indexes
        if idx.name is not None
    }
    expected_indexes = {
        "ix_workspaces_owner_updated",
        "ix_sources_workspace_status",
        "ix_sources_owner_workspace",
        "ix_sources_object",
        "ix_chunks_workspace_source_page",
        "ix_chunks_owner_workspace",
        "ix_chunks_search_tsv",
        "ix_chunks_embedding_hnsw",
        "ix_conversations_owner_workspace_updated",
        "ix_messages_conversation_created",
        "ix_messages_owner_workspace",
        "ix_audits_owner_workspace_created",
    }
    assert expected_indexes == all_index_names

    # Verify exact enum names and values
    assert [e.value for e in models.SourceStatus] == [
        "pending",
        "parsing",
        "indexing",
        "ready",
        "failed",
        "deleting",
    ]
    assert [e.value for e in models.DocType] == ["syllabus", "notes", "pyq", "other"]
    assert [e.value for e in models.ChunkContentType] == [
        "text",
        "table",
        "formula",
        "mixed",
    ]
    assert [e.value for e in models.ExtractionMethod] == ["embedded", "ocr"]
    assert [e.value for e in models.MessageRole] == ["user", "assistant"]


def test_alembic_revision_graph_loads_cleanly() -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    alembic_cfg = Config(str(backend_dir / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(alembic_cfg)

    heads = script.get_heads()
    assert heads == ["20261215_0005"]

    revisions = list(script.walk_revisions())
    assert [rev.revision for rev in revisions] == [
        "20261215_0005",
        "20261209_0004",
        "20261208_0003",
        "20261207_0002",
        "20261206_0001",
    ]
    for newer, older in itertools.pairwise(revisions):
        assert newer.down_revision == older.revision
    sql_buf = StringIO()
    sql_cfg = Config(str(backend_dir / "alembic.ini"))
    sql_cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    with redirect_stdout(sql_buf):
        command.upgrade(sql_cfg, "20261208_0003:20261209_0004", sql=True)
    rendered_sql = sql_buf.getvalue()
    assert "ADD COLUMN grounding_mode" in rendered_sql
    assert "ADD COLUMN web_citations_json" in rendered_sql
    assert (
        "UPDATE messages SET grounding_mode = 'abstained' "
        "WHERE role = 'assistant' AND abstained = true"
    ) in rendered_sql
