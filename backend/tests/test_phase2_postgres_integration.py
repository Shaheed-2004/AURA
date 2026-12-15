from __future__ import annotations

import os

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models import SourceStatus
from app.repositories.postgres import PostgresPhase1Store
from app.repositories.protocols import SourceAbortedError
from tests.test_phase2_hybrid_retrieval import QUERY_VECTOR, _add_source


@pytest.fixture
async def postgres_connection():
    url = os.environ.get("AURA_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set AURA_TEST_POSTGRES_URL to a disposable database migrated to head.")

    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                sessions = async_sessionmaker(
                    connection,
                    expire_on_commit=False,
                    autoflush=False,
                    join_transaction_mode="create_savepoint",
                )
                yield connection, sessions
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


async def test_filtered_hnsw_returns_full_exact_ranking_for_distant_source(
    postgres_connection,
) -> None:
    connection, sessions = postgres_connection
    scan_sizes = []

    class TrackingStore(PostgresPhase1Store):
        async def _fetch_candidates(self, session, stmt):
            rows = await super()._fetch_candidates(session, stmt)
            scan_sizes.append(len(rows))
            return rows

    store = TrackingStore(sessions)
    workspace = await store.create_workspace("hnsw-fixture", "HNSW filtering")
    near_source = await _add_source(store, workspace, "Near.pdf")
    distant_source = await _add_source(store, workspace, "Distant.pdf")
    total = 2_300
    for source, nearest in ((near_source, True), (distant_source, False)):
        await connection.execute(
            text("""
            INSERT INTO chunks (
                workspace_id, source_id, owner_id, ordinal, text, page_start, page_end,
                page_segments_json, extraction_method, embedding, content_sha256
            )
            SELECT :workspace_id, :source_id, :owner_id, ordinal, 'course notes', 1, 1, '[]',
                   'embedded',
                   (ARRAY[similarity, sqrt(1.0 - similarity * similarity)]
                       || array_fill(0.0::float8, ARRAY[766]))::vector,
                   repeat('a', 64)
            FROM (
                SELECT ordinal,
                       CASE WHEN :nearest THEN 1.0 ELSE 0.5 - ordinal / 10000.0 END AS similarity
                FROM generate_series(0, :total - 1) AS ordinal
            ) AS vectors
            """),
            {
                "workspace_id": workspace.id,
                "source_id": source,
                "owner_id": workspace.owner_id,
                "nearest": nearest,
                "total": total,
            },
        )

    # Encourage HNSW for the indexable ordering and force a short candidate scan.
    await connection.execute(text("ANALYZE chunks"))
    await connection.execute(text("SET LOCAL enable_seqscan = off"))
    await connection.execute(text("SET LOCAL enable_sort = off"))
    await connection.execute(text("SET LOCAL hnsw.ef_search = 1"))
    await connection.execute(text("SET LOCAL hnsw.max_scan_tuples = 1"))

    ready = await store.get_source_by_id(distant_source)
    assert ready is not None and ready.status == SourceStatus.READY
    rows = await store.search_dense_chunks(
        workspace.id,
        workspace.owner_id,
        QUERY_VECTOR,
        source_ids=[distant_source],
        limit=30,
    )
    assert len(rows) == 30
    assert all(row.source_id == distant_source for row in rows)
    assert [row.ordinal for row in rows] == list(range(30))
    assert [row.raw_score for row in rows] == pytest.approx(
        [0.5 - offset / 10000.0 for offset in range(30)], abs=1e-6
    )
    if len(scan_sizes) == 2:
        assert scan_sizes[0] < 30
    print(f"Scoped PostgreSQL scan row counts: {scan_sizes}")


async def test_postgres_embedding_writes_are_scoped_and_fenced(postgres_connection) -> None:
    _, sessions = postgres_connection
    store = PostgresPhase1Store(sessions)
    workspace = await store.create_workspace("fence-fixture", "Fenced writes")
    source = await _add_source(
        store,
        workspace,
        "Notes.pdf",
        status=SourceStatus.INDEXING,
        texts=["scheduling", "deadlocks"],
        vectors=[None, None],
    )
    scope = (source, workspace.id, workspace.owner_id)
    first, second = await store.list_chunks_for_indexing(*scope)
    await store.update_source_progress(
        source, expected_attempt=1, status=SourceStatus.FAILED, retryable=True
    )
    retry = await store.reset_source_for_retry(workspace.id, source, workspace.owner_id)
    assert retry is not None and retry.ingestion_attempt == 2
    await store.update_source_progress(source, expected_attempt=2, status=SourceStatus.INDEXING)
    with pytest.raises(SourceAbortedError):
        await store.update_chunk_embeddings(*scope, [(first.id, QUERY_VECTOR)], expected_attempt=1)
    with pytest.raises(SourceAbortedError):
        await store.update_chunk_embeddings(
            source, workspace.id, "another-user", [(first.id, QUERY_VECTOR)], expected_attempt=2
        )
    assert await store.count_unembedded_chunks(*scope) == 2
    assert (
        await store.update_chunk_embeddings(
            *scope, [(first.id, QUERY_VECTOR), (second.id, QUERY_VECTOR)], expected_attempt=2
        )
        == 2
    )
    assert await store.count_unembedded_chunks(*scope) == 0


async def test_postgres_transfer_limit(postgres_connection):
    _, sessions = postgres_connection
    store = PostgresPhase1Store(sessions)
    assert not await store.reserve_pdf_transfer(202601, 11, 10)
    assert await store.reserve_pdf_transfer(202601, 6, 10)
    assert not await store.reserve_pdf_transfer(202601, 5, 10)
    assert await store.reserve_pdf_transfer(202601, 4, 10)


async def test_final_source_quota_rechecked_at_commit(postgres_connection):
    from app.core.errors import AppError

    _, sessions = postgres_connection
    store = PostgresPhase1Store(sessions, max_user_sources=1)
    first = await store.create_workspace("quota-fixture", "First")
    second = await store.create_workspace("quota-fixture", "Second")
    await _add_source(store, first, "First.pdf")
    with pytest.raises(AppError) as error:
        await _add_source(store, second, "Second.pdf")
    assert error.value.code == "USER_SOURCE_QUOTA_EXCEEDED"
