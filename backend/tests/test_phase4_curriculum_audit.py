from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import DEMO_WORKSPACE_ID
from app.core.errors import AppError
from app.db.models import ChunkContentType, DocType, ExtractionMethod, SourceStatus
from app.repositories.protocols import AUDIT_STALE_TIMEOUT_CODE, AUDIT_STALE_TIMEOUT_MESSAGE
from app.retrieval.rrf import FusedChunk
from app.services.curriculum_audit import (
    ALGORITHM_VERSION,
    _passage_evidence,
    _terms,
    _topic_result,
    extract_topics,
)
from app.services.demo_seed import DEMO_AUDIT_ID, DEMO_NOTES_SOURCE_ID, DEMO_SYLLABUS_SOURCE_ID
from app.services.watchdog import run_startup_reconciliation, run_watchdog_once
from tests import test_phase2_postgres_integration
from tests.test_phase1_workspaces_auth import _make_auth_app, _token
from tests.test_phase2_hybrid_retrieval import QUERY_VECTOR, _add_source

postgres_connection = test_phase2_postgres_integration.postgres_connection
_DEMO = f"/api/workspaces/{DEMO_WORKSPACE_ID}"


@pytest.fixture
async def audit_workspace():
    app, key, issuer, audience = _make_auth_app()
    store = app.state.phase1_store
    workspace = await store.create_workspace("alice", "Audit workspace")
    bob = await store.create_workspace("bob", "Other workspace")
    syllabus = await _add_source(
        store, workspace, "Syllabus.pdf", doc_type=DocType.SYLLABUS,
        texts=[(
            "Module 1: Scheduling\n1.1 Round Robin\n• Lottery scheduling policy proof\n"
            "Unit 2 - Memory and distributed systems\n- FIFO replacement; Kubernetes autoscaling"
        )],
        vectors=[QUERY_VECTOR],
    )
    notes = await _add_source(
        store, workspace, "Notes.pdf",
        texts=["Round Robin uses time slices.", "FIFO replacement is taught with a queue."],
        vectors=[QUERY_VECTOR, QUERY_VECTOR],
    )
    pyq = await _add_source(
        store, workspace, "PYQ.pdf", doc_type=DocType.PYQ,
        texts=["Define a scheduling quantum. Explain FIFO replacement."], vectors=[QUERY_VECTOR],
    )
    pending = await _add_source(store, workspace, "Pending.pdf", status=SourceStatus.PENDING)
    pending_syllabus = await _add_source(
        store, workspace, "Pending syllabus.pdf",
        status=SourceStatus.PENDING, doc_type=DocType.SYLLABUS,
    )
    other_doc = await _add_source(store, workspace, "Other.pdf", doc_type=DocType.OTHER)
    foreign = await _add_source(store, bob, "Foreign.pdf")
    headers = {"Authorization": f"Bearer {_token(key, issuer, audience, 'alice')}"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", headers=headers,
    ) as client:
        yield app, client, workspace, {
            "syllabus": syllabus, "notes": notes, "pyq": pyq, "pending": pending,
            "pending_syllabus": pending_syllabus, "other": other_doc, "foreign": foreign,
        }, {"Authorization": f"Bearer {_token(key, issuer, audience, 'bob')}"}


def payload(syllabus, *comparisons):
    return {
        "syllabus_source_id": str(syllabus),
        "comparison_source_ids": [str(source_id) for source_id in comparisons],
    }


async def test_post_validates_syllabus_and_every_comparison(audit_workspace):
    _, client, workspace, ids, _ = audit_workspace
    url = f"/api/workspaces/{workspace.id}/curriculum-audit"
    for invalid in (ids["notes"], ids["pending_syllabus"], uuid4()):
        response = await client.post(url, json=payload(invalid, ids["notes"]))
        assert (response.status_code, response.json()["error"]["code"]) == (
            422, "INVALID_SYLLABUS_SOURCE",
        )
    for invalid in (ids["syllabus"], ids["pending"], ids["foreign"], ids["other"], uuid4()):
        response = await client.post(url, json=payload(ids["syllabus"], ids["notes"], invalid))
        assert (response.status_code, response.json()["error"]["code"]) == (
            422, "INVALID_COMPARISON_SOURCES",
        )
    response = await client.post(url, json=payload(ids["syllabus"]))
    assert (response.status_code, response.json()["error"]["code"]) == (
        422, "INVALID_COMPARISON_SOURCES",
    )


async def test_background_audit_persists_statuses_and_real_provenance(audit_workspace):
    app, client, workspace, ids, _ = audit_workspace
    url = f"/api/workspaces/{workspace.id}/curriculum-audit"
    response = await client.post(
        url, json=payload(ids["syllabus"], ids["notes"], ids["notes"], ids["pyq"]),
    )
    assert response.status_code == 202
    accepted = response.json()
    assert set(accepted) == {"audit_id", "status"} and accepted["status"] == "processing"
    response = await client.get(f"{url}/{accepted['audit_id']}")
    assert response.status_code == 200
    audit = response.json()
    assert audit["status"] == "ready"
    assert audit["comparison_source_ids"] == [str(ids["notes"]), str(ids["pyq"])]
    topics = {topic["topic"]: topic for topic in audit["topics"]}
    assert topics["Round Robin"]["status"] == "covered"
    assert topics["FIFO replacement"]["status"] == "covered"
    assert [(c["doc_type"], c["evidence_kind"]) for c in topics["FIFO replacement"]["citations"]] == [
        ("notes", "explanation"), ("pyq", "question"),
    ]
    assert topics["Lottery scheduling policy proof"]["status"] == "weak"
    assert topics["Kubernetes autoscaling"]["status"] == "missing"
    assert topics["FIFO replacement"]["module"] == "Unit 2 - Memory and distributed systems"
    assert topics["Kubernetes autoscaling"]["citations"] == []

    store = app.state.phase1_store
    sources = {source.id: source for source in await store.list_sources(workspace.id, "alice")}
    chunks = {
        str(chunk.id): chunk
        for source_id in (ids["notes"], ids["pyq"])
        for chunk in await store.list_source_chunks(workspace.id, source_id, "alice")
    }
    methods = set()
    for topic in topics.values():
        citations = topic["citations"]
        assert 0 <= topic["coverage_score"] <= 1
        if topic["status"] == "missing":
            assert citations == []
            continue
        assert 1 <= len(citations) <= 2
        for citation in citations:
            chunk = chunks[citation["chunk_id"]]
            source = sources[chunk.source_id]
            methods.add(citation["extraction_method"])
            assert citation.pop("evidence_kind") in {"question", "mention", "explanation"}
            assert citation == {
                "chunk_id": str(chunk.id), "source_id": str(source.id), "source_name": source.filename,
                "doc_type": source.doc_type.value, "page_start": chunk.page_start,
                "page_end": chunk.page_end, "excerpt": chunk.text,
                "extraction_method": chunk.extraction_method.value,
            }
    assert methods == {"embedded", "ocr"}


async def test_stale_audit_reconciliation_fences_by_timeout(audit_workspace):
    app, client, workspace, ids, _ = audit_workspace
    store = app.state.phase1_store
    now = datetime.now(UTC)

    fresh = await store.create_curriculum_audit(
        workspace.id, "alice", syllabus_source_id=ids["syllabus"],
        comparison_source_ids=[ids["notes"]], algorithm_version=ALGORITHM_VERSION,
    )
    stale = await store.create_curriculum_audit(
        workspace.id, "alice", syllabus_source_id=ids["syllabus"],
        comparison_source_ids=[ids["notes"]], algorithm_version=ALGORITHM_VERSION,
    )
    # Active audit updated 30s ago; abandoned audit updated >300s ago.
    store._audits[fresh.id] = replace(fresh, updated_at=now - timedelta(seconds=30))
    store._audits[stale.id] = replace(stale, updated_at=now - timedelta(seconds=310))

    fresh_url = f"/api/workspaces/{workspace.id}/curriculum-audit/{fresh.id}"
    stale_url = f"/api/workspaces/{workspace.id}/curriculum-audit/{stale.id}"
    pending = await client.get(fresh_url)
    assert pending.status_code == 202
    assert pending.json()["status"] == "processing" and pending.json()["topics"] == []

    # Startup reconciliation leaves fresh audit alive and fails only stale audit (plus the 2 pending fixture sources).
    startup_interrupted, _ = await run_startup_reconciliation(
        store, app.state.object_storage, app.state.settings, now=now,
    )
    assert startup_interrupted == 3
    still_processing = await client.get(fresh_url)
    assert still_processing.status_code == 202
    assert still_processing.json()["status"] == "processing"

    failed = await client.get(stale_url)
    assert failed.status_code == 200
    assert failed.json()["status"] == "failed"
    assert failed.json()["error_code"] == AUDIT_STALE_TIMEOUT_CODE
    assert failed.json()["error_message"] == AUDIT_STALE_TIMEOUT_MESSAGE
    assert failed.json()["topics"] == []
    assert await store.update_curriculum_audit(stale.id, workspace.id, "alice", status="ready") is None

    # Watchdog also preserves the fresh 30s audit, then fails it once it passes 300s.
    stalled_now, _ = await run_watchdog_once(
        store, app.state.settings, app.state.object_storage, now=now,
    )
    assert stalled_now == 0
    assert (await client.get(fresh_url)).status_code == 202

    stalled_later, _ = await run_watchdog_once(
        store, app.state.settings, app.state.object_storage, now=now + timedelta(seconds=280),
    )
    assert stalled_later == 1
    fresh_failed = await client.get(fresh_url)
    assert fresh_failed.status_code == 200
    assert fresh_failed.json()["error_code"] == AUDIT_STALE_TIMEOUT_CODE


async def test_run_audit_touches_updated_at_periodically(audit_workspace, monkeypatch):
    app, _, workspace, ids, _ = audit_workspace
    store = app.state.phase1_store
    seed, = await store.list_source_chunks(workspace.id, ids["syllabus"], "alice")
    many_topics = replace(
        seed,
        text="Module 1: Systems\n" + "\n".join(f"- Topic {i}" for i in range(12)),
    )
    await store.replace_source_chunks(
        ids["syllabus"], workspace.id, "alice",
        [replace(seed, text=many_topics.text)],
        expected_attempt=(await store.get_source_by_id(ids["syllabus"])).ingestion_attempt,
    )
    audit = await store.create_curriculum_audit(
        workspace.id, "alice", syllabus_source_id=ids["syllabus"],
        comparison_source_ids=[ids["notes"]], algorithm_version=ALGORITHM_VERSION,
    )
    touches = 0
    original_touch = store.touch_curriculum_audit

    async def spy_touch(audit_id, ws_id, owner_id):
        nonlocal touches
        touches += 1
        return await original_touch(audit_id, ws_id, owner_id)

    monkeypatch.setattr(store, "touch_curriculum_audit", spy_touch)
    await app.state.curriculum_audit_service.run_audit(audit.id, workspace.id, "alice")
    assert touches == 12
    finished = await store.get_curriculum_audit(workspace.id, audit.id, "alice")
    assert finished is not None and finished.status == "ready"


async def test_run_audit_stops_immediately_when_touch_returns_none_or_false(
    audit_workspace, monkeypatch,
):
    app, _, workspace, ids, _ = audit_workspace
    store = app.state.phase1_store
    seed, = await store.list_source_chunks(workspace.id, ids["syllabus"], "alice")
    many_topics = replace(
        seed,
        text="Module 1: Systems\n" + "\n".join(f"- Topic {i}" for i in range(6)),
    )
    await store.replace_source_chunks(
        ids["syllabus"], workspace.id, "alice",
        [replace(seed, text=many_topics.text)],
        expected_attempt=(await store.get_source_by_id(ids["syllabus"])).ingestion_attempt,
    )
    audit = await store.create_curriculum_audit(
        workspace.id, "alice", syllabus_source_id=ids["syllabus"],
        comparison_source_ids=[ids["notes"]], algorithm_version=ALGORITHM_VERSION,
    )
    retrievals = 0
    original_retrieve = app.state.retrieval_service.retrieve

    async def spy_retrieve(**kwargs):
        nonlocal retrievals
        retrievals += 1
        return await original_retrieve(**kwargs)

    async def aborted_touch(_audit_id, _ws_id, _owner_id):
        return None

    monkeypatch.setattr(app.state.retrieval_service, "retrieve", spy_retrieve)
    monkeypatch.setattr(store, "touch_curriculum_audit", aborted_touch)
    await app.state.curriculum_audit_service.run_audit(audit.id, workspace.id, "alice")
    assert retrievals == 1


async def test_store_create_audit_validates_comparison_sources_atomically(audit_workspace):
    app, _, workspace, ids, _ = audit_workspace
    store = app.state.phase1_store
    await store.mark_source_deleting(workspace.id, ids["pyq"], "alice")
    for bad in ([], [ids["pyq"]], [ids["other"]], [ids["foreign"]], [ids["syllabus"]]):
        with pytest.raises(AppError) as exc:
            await store.create_curriculum_audit(
                workspace.id, "alice", syllabus_source_id=ids["syllabus"],
                comparison_source_ids=bad, algorithm_version=ALGORITHM_VERSION,
            )
        assert (exc.value.status_code, exc.value.code) == (422, "INVALID_COMPARISON_SOURCES")


async def test_job_failure_returns_safe_error(audit_workspace, monkeypatch):
    app, client, workspace, ids, _ = audit_workspace

    async def fail_retrieval(**_kwargs):
        raise RuntimeError("provider details")

    monkeypatch.setattr(app.state.retrieval_service, "retrieve", fail_retrieval)
    url = f"/api/workspaces/{workspace.id}/curriculum-audit"
    accepted = await client.post(url, json=payload(ids["syllabus"], ids["notes"]))
    failed = await client.get(f"{url}/{accepted.json()['audit_id']}")
    assert failed.status_code == 200
    assert failed.json()["status"] == "failed"
    assert failed.json()["error_code"] == "AUDIT_FAILED"
    assert failed.json()["topics"] == []
    assert "provider details" not in failed.text


async def test_audit_list_order_and_ownership(audit_workspace):
    app, client, workspace, ids, bob = audit_workspace
    url = f"/api/workspaces/{workspace.id}"
    request = payload(ids["syllabus"], ids["notes"])
    older = (await client.post(f"{url}/curriculum-audit", json=request)).json()["audit_id"]
    newer = (await client.post(f"{url}/curriculum-audit", json=request)).json()["audit_id"]
    listing = await client.get(f"{url}/curriculum-audits")
    assert listing.status_code == 200
    assert [(a["id"], a["topic_count"]) for a in listing.json()["items"]] == [(newer, 4), (older, 4)]
    detail = f"{url}/curriculum-audit/{newer}"
    assert (await client.get(detail, headers=bob)).json()["error"]["code"] == "AUDIT_NOT_FOUND"
    assert (await client.get(detail, headers=bob)).status_code == 404
    assert (await client.get(f"{url}/curriculum-audits", headers=bob)).status_code == 404
    assert (await client.post(f"{url}/curriculum-audit", headers=bob, json=request)).status_code == 404
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as anon:
        for path in (detail, f"{url}/curriculum-audits"):
            response = await anon.get(path)
            assert (response.status_code, response.json()["error"]["code"]) == (401, "AUTH_REQUIRED")
        assert (await anon.post(f"{url}/curriculum-audit", json=request)).status_code == 401

    assert await app.state.phase1_store.update_curriculum_audit(
        UUID(newer), workspace.id, "bob", status="failed",
    ) is None


async def test_demo_audit_is_public_read_only_and_uses_ip_bucket(audit_workspace):
    app, client, _, _, _ = audit_workspace
    app.state.settings.rate_limit_ip_per_minute = 2
    listing = f"{_DEMO}/curriculum-audits"
    detail = f"{_DEMO}/curriculum-audit/{DEMO_AUDIT_ID}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as anon:
        response = await anon.get(listing)
        assert response.status_code == 200
        assert [a["id"] for a in response.json()["items"]] == [str(DEMO_AUDIT_ID)]
        response = await anon.get(detail)
        assert response.status_code == 200
    audit = response.json()
    assert audit["status"] == "ready"
    assert {t["status"] for t in audit["topics"]} == {"covered", "weak", "missing"}
    chunks = await app.state.phase1_store.list_source_chunks(
        UUID(DEMO_WORKSPACE_ID), DEMO_NOTES_SOURCE_ID, None,
    )
    for topic in audit["topics"]:
        assert bool(topic["citations"]) == (topic["status"] != "missing")
        assert all(c["chunk_id"] in {str(chunk.id) for chunk in chunks} for c in topic["citations"])
    response = await client.get(detail)
    assert response.status_code == 429 and response.headers["Retry-After"]
    response = await client.post(
        f"{_DEMO}/curriculum-audit", json=payload(DEMO_SYLLABUS_SOURCE_ID, DEMO_NOTES_SOURCE_ID),
    )
    assert (response.status_code, response.json()["error"]["code"]) == (403, "DEMO_READ_ONLY")


async def test_extracts_and_bounds_topics_across_chunks(audit_workspace):
    app, _, workspace, ids, _ = audit_workspace
    seed, = await app.state.phase1_store.list_source_chunks(workspace.id, ids["syllabus"], "alice")
    first = replace(seed, text="Chapter 3: Scheduling\n3.1 First topic; second topic\n• First topic")
    second = replace(seed, text="– Another topic, and fourth topic\n" + "\n".join(
        f"- Topic {index}" for index in range(50)
    ))
    topics = extract_topics([first, second])
    assert len(topics) == 40
    assert topics[:4] == [
        ("Chapter 3: Scheduling", label)
        for label in ("First topic", "second topic", "Another topic", "fourth topic")
    ]
    expanded = replace(seed, text="• First-in, first-out page replacement, Paging")
    assert extract_topics([expanded]) == [(None, "First-in, first-out page replacement"), (None, "Paging")]
    unstructured = replace(seed, text="Formal language theory. Additional details.")
    assert extract_topics([unstructured]) == [(None, "Formal language theory")]


async def test_extract_topics_preserves_last_topic_before_page_footer(audit_workspace):
    app, _, workspace, ids, _ = audit_workspace
    seed, = await app.state.phase1_store.list_source_chunks(workspace.id, ids["syllabus"], "alice")
    page_1 = replace(
        seed,
        page_start=1,
        page_end=1,
        page_segments_json=[],
        text="CS701 Official Syllabus\nModule 1: Process Management\n- CPU Scheduling\n- Deadlock Avoidance\n2",
    )
    page_2 = replace(
        seed,
        page_start=2,
        page_end=2,
        page_segments_json=[],
        text="CS701 Official Syllabus\n- Virtual Memory Paging\nPage 2 of 4",
    )
    topics = extract_topics([page_1, page_2])
    assert topics == [
        ("Module 1: Process Management", "CPU Scheduling"),
        ("Module 1: Process Management", "Deadlock Avoidance"),
        ("Module 1: Process Management", "Virtual Memory Paging"),
    ]

    # Unstructured fallback should ignore filtered repeated headers, page numbers, and noise headings
    fallback_p1 = replace(
        seed,
        page_start=1,
        page_end=1,
        page_segments_json=[],
        section_heading="CS701 Official Syllabus",
        text="CS701 Official Syllabus\nFormal language theory. Additional details.\n1",
    )
    fallback_p2 = replace(
        seed,
        page_start=2,
        page_end=2,
        page_segments_json=[],
        section_heading="CS701 Official Syllabus",
        text="CS701 Official Syllabus\n2",
    )
    assert extract_topics([fallback_p1, fallback_p2]) == [(None, "Formal language theory")]


@pytest.mark.parametrize("prefix", ["", "Unrelated background material. " * 15])
def test_multi_page_chunk_cites_supporting_page_segment(prefix):
    source_id = uuid4()
    chunk = FusedChunk(
        chunk_id=uuid4(),
        source_id=source_id,
        source_name="Notes.pdf",
        workspace_id=uuid4(),
        owner_id="alice",
        text=f"Introductory overview of processes.\n\n{prefix}Banker algorithm prevents deadlock safely.",
        section_heading=None,
        content_type=ChunkContentType.TEXT,
        page_start=1,
        page_end=2,
        page_segments_json=[
            {
                "page_number": 1,
                "text": "Introductory overview of processes.",
                "extraction_method": "embedded",
            },
            {
                "page_number": 2,
                "text": prefix + "Banker algorithm prevents deadlock safely.",
                "extraction_method": "ocr",
            },
        ],
        extraction_method=ExtractionMethod.EMBEDDED,
        dense_rank=1,
        lexical_rank=1,
        rrf_score=2 / 61,
    )
    result = _topic_result(
        "Module 1",
        "Banker algorithm deadlock",
        [chunk],
        {source_id: DocType.NOTES},
        rrf_k=60,
    )
    assert result["status"] == "covered"
    assert len(result["citations"]) == 1
    citation = result["citations"][0]
    assert citation["page_start"] == 2
    assert citation["page_end"] == 2
    assert citation["extraction_method"] == "ocr"
    assert citation["excerpt"] == "Banker algorithm prevents deadlock safely."


async def test_postgres_audit_persistence_and_reconciliation(postgres_connection):
    from app.repositories.postgres import PostgresPhase1Store

    _, sessions = postgres_connection
    store = PostgresPhase1Store(sessions)
    workspace = await store.create_workspace("audit-fixture", "Audit fixtures")
    owner = workspace.owner_id
    syllabus = await _add_source(store, workspace, "Syllabus.pdf", doc_type=DocType.SYLLABUS)
    notes = await _add_source(store, workspace, "Notes.pdf")
    deleting_notes = await _add_source(store, workspace, "DeletingNotes.pdf")
    await store.mark_source_deleting(workspace.id, deleting_notes, owner)
    with pytest.raises(AppError) as exc:
        await store.create_curriculum_audit(
            workspace.id, owner, syllabus_source_id=syllabus,
            comparison_source_ids=[deleting_notes], algorithm_version=ALGORITHM_VERSION,
        )
    assert (exc.value.status_code, exc.value.code) == (422, "INVALID_COMPARISON_SOURCES")

    common = {
        "syllabus_source_id": syllabus,
        "comparison_source_ids": [notes],
        "algorithm_version": ALGORITHM_VERSION,
    }
    finished = await store.create_curriculum_audit(workspace.id, owner, **common)
    fresh_processing = await store.create_curriculum_audit(workspace.id, owner, **common)
    stale_processing = await store.create_curriculum_audit(workspace.id, owner, **common)
    assert await store.get_curriculum_audit(workspace.id, finished.id, "foreign") is None
    assert await store.update_curriculum_audit(
        finished.id, workspace.id, "foreign", status="ready",
    ) is None
    result = {"topics": [{"topic": "Example"}]}
    ready = await store.update_curriculum_audit(
        finished.id, workspace.id, owner, status="ready", result_json=result,
    )
    assert ready is not None and ready.result_json == result
    await store.touch_curriculum_audit(fresh_processing.id, workspace.id, owner)
    stale_cutoff = fresh_processing.updated_at - timedelta(seconds=1)
    # Mark stale_processing stale relative to cutoff by moving cutoff past stale_processing when testing
    from sqlalchemy import update as sa_update

    from app.db.models import CurriculumAudit
    async with sessions() as session:
        await session.execute(
            sa_update(CurriculumAudit)
            .where(CurriculumAudit.id == stale_processing.id)
            .values(updated_at=fresh_processing.updated_at - timedelta(seconds=310))
        )
        await session.commit()
    reconciled = await store.reconcile_stale_audits(stale_cutoff)
    assert [row.id for row in reconciled] == [stale_processing.id]
    stale_after = await store.get_curriculum_audit(workspace.id, stale_processing.id, owner)
    fresh_after = await store.get_curriculum_audit(workspace.id, fresh_processing.id, owner)
    assert stale_after is not None and stale_after.error_code == AUDIT_STALE_TIMEOUT_CODE
    assert fresh_after is not None and fresh_after.status == "processing"
    items = await store.list_curriculum_audits(workspace.id, owner)
    expected = sorted(
        [(stale_after.id, "failed", 0, stale_processing.created_at),
         (fresh_after.id, "processing", 0, fresh_processing.created_at),
         (finished.id, "ready", 1, finished.created_at)],
        key=lambda item: (item[3], item[0]),
        reverse=True,
    )
    assert [(item.id, item.status, item.topic_count, item.created_at) for item in items] == expected


@pytest.mark.parametrize("similarity,status", [(0.91, "weak"), (0.2, "missing"), (None, "missing")])
def test_paraphrase_requires_absolute_semantic_evidence(similarity, status):
    source_id = uuid4()
    chunk = FusedChunk(
        chunk_id=uuid4(), source_id=source_id, source_name="Notes.pdf",
        workspace_id=uuid4(), owner_id="alice",
        text="Every task waits forever for a resource held by the next task.",
        section_heading=None, content_type=ChunkContentType.TEXT,
        page_start=3, page_end=3, page_segments_json=[],
        extraction_method=ExtractionMethod.EMBEDDED, dense_rank=1, lexical_rank=None,
        rrf_score=1 / 61, dense_similarity=similarity,
    )
    result = _topic_result(None, "Circular dependency deadlock", [chunk], {source_id: DocType.NOTES}, 60)
    assert result["status"] == status
    assert [c["page_start"] for c in result["citations"]] == ([3] if status == "weak" else [])


@pytest.mark.parametrize("kind,text,status", [
    (DocType.PYQ, "Explain FIFO page replacement", "weak"),
    (DocType.PYQ, "Q. 1 (a) Explain FIFO page replacement with a suitable example.", "weak"),
    (DocType.PYQ, "Explain the working of:\nFIFO page replacement with an example.", "weak"),
    (DocType.PYQ, "FIFO page replacement\nexplain with a suitable example.", "weak"),
    (DocType.PYQ, "Consider the following reference string and explain FIFO page replacement.", "weak"),
    (DocType.PYQ, "Explain FIFO page replacement\nAnswer: FIFO page replacement evicts the oldest page first.", "covered"),
    (DocType.PYQ, "Explain FIFO page replacement\nFIFO page replacement evicts the oldest page first.", "covered"),
    (DocType.NOTES, "FIFO page replacement algorithm and examples", "weak"),
    (DocType.NOTES, "FIFO page replacement: refer to chapter 5 for details.", "weak"),
    (DocType.PYQ, "FIFO page replacement — explain with an example", "weak"),
    (DocType.NOTES, "FIFO page replacement\nrefer to chapter 5 for details.", "weak"),
    (DocType.NOTES, "FIFO page replacement\nlru page replacement evicts the least recently used page.", "weak"),
    (DocType.NOTES, "FIFO Page Replacement\nevicts the oldest page first.", "covered"),
    (DocType.PYQ, "(a) Explain the working of\nFIFO page replacement with an example.", "weak"),
    (DocType.NOTES, "Under memory pressure, " * 18 + "FIFO page replacement evicts the oldest page.", "covered"),
    (DocType.PYQ, "Explain the working of\nFIFO page replacement with a suitable example.", "weak"),
    (DocType.PYQ, "Explain FIFO page replacement.\nLRU page replacement evicts the least recently used page.", "weak"),
    (DocType.NOTES, "LRU page replacement evicts the least recently used page.", "weak"),
    (DocType.NOTES, "FIFO Page Replacement Algorithm and Examples", "weak"),
    (DocType.NOTES, "FIFO Page Replacement Algorithm and Examples\nLRU page replacement uses access history.", "weak"),
    (DocType.NOTES, "In FIFO page replacement, write operations do not change the insertion order", "covered"),
    (DocType.NOTES, "FIFO page replacement\nevicts the oldest loaded page.", "covered"),
    (DocType.PYQ, "With an example, write a note on FIFO page replacement.", "weak"),
    (DocType.NOTES, "Define a semaphore. " * 20 + "FIFO page replacement evicts the oldest page.", "covered"),
    (DocType.PYQ, "With a suitable example, explain FIFO page replacement", "weak"),
    (DocType.PYQ, "(a) Using a diagram, describe FIFO page replacement.", "weak"),
    (DocType.PYQ, "With an example explain FIFO page replacement.", "weak"),
    (DocType.PYQ, "Given three frames, briefly discuss FIFO page replacement.", "weak"),
    (DocType.NOTES, "In FIFO page replacement, the oldest page is evicted first.", "covered"),
    (DocType.NOTES, "These examples explain FIFO page replacement by tracing evictions.", "covered"),
    (DocType.NOTES, "In FIFO page replacement, when memory fills the oldest page leaves.", "covered"),
    (DocType.PYQ, "Explain FIFO page replacement with a suitable example", "weak"),
    (DocType.PYQ, "(a) Explain FIFO page replacement with a suitable example", "weak"),
    (DocType.PYQ, "(i) Explain FIFO page replacement with a suitable example", "weak"),
    (DocType.PYQ, "Q2(b) (iii) Explain FIFO page replacement with a suitable example", "weak"),
    (DocType.PYQ, "1. a) Explain FIFO page replacement with a suitable example", "weak"),
    (DocType.NOTES, "(a) FIFO page replacement evicts the oldest loaded page.", "covered"),
    (DocType.NOTES, "FIFO page replacement", "weak"),
    (DocType.NOTES, "Chapter 2: FIFO page replacement and memory management", "weak"),
    (DocType.PYQ, "Explain FIFO page replacement.\nDefine a semaphore.", "weak"),
    (DocType.NOTES, "Q1. Explain FIFO page replacement with an example.", "weak"),
    (DocType.NOTES, "FIFO page replacement evicts the oldest loaded page.", "covered"),
])
def test_coverage_requires_explanation(kind, text, status):
    source_id = uuid4()
    chunk = FusedChunk(
        chunk_id=uuid4(), source_id=source_id, source_name="Material.pdf",
        workspace_id=uuid4(), owner_id="alice", text=text,
        section_heading=None, content_type=ChunkContentType.TEXT,
        page_start=1, page_end=1, page_segments_json=[],
        extraction_method=ExtractionMethod.EMBEDDED, dense_rank=1, lexical_rank=1,
        rrf_score=2 / 61, dense_similarity=0.99,
    )
    result = _topic_result(None, "FIFO page replacement", [chunk], {source_id: kind}, 60)
    assert result["status"] == status
    assert (result["coverage_score"] >= 0.55) == (status == "covered")
    assert result["citations"][0]["doc_type"] == kind.value
    if status == "covered":
        citation = result["citations"][0]
        assert citation["evidence_kind"] == "explanation"
        assert "fifo page replacement" in citation["excerpt"].casefold()
        assert len(citation["excerpt"]) <= 320
    elif kind == DocType.PYQ:
        assert result["citations"][0]["evidence_kind"] == "question"
        assert result["coverage_score"] == 0.4


@pytest.mark.parametrize("topic,passage,expected", [
    ("FIFO", "First-in, first-out page replacement evicts the oldest page.", "covered"),
    ("FIFO", "First in first out page replacement evicts the oldest page.", "covered"),
    ("LRU", "Least recently used page replacement tracks recent accesses.", "covered"),
    ("LRU", "LRU page replacement evicts the least recently used page.", "covered"),
    ("LRU", "LRU page replacement (least recently used)", "weak"),
    ("FIFO", "FIFO page replacement was not discussed in this chapter.", "weak"),
    ("FIFO", "First‑in, first‑out page replacement evicts the oldest page.", "covered"),
    ("First-in, first-out", "FIFO page replacement evicts the oldest page.", "covered"),
    ("FIFO", "Explain first-in, first-out page replacement with an example.", "weak"),
    ("FIFO", "First-in, first-out page replacement", "weak"),
    ("FIFO", "Least recently used page replacement evicts the least recent page.", "weak"),
    ("LRU", "First-in, first-out page replacement evicts the oldest page.", "weak"),
    ("FIFO", "First-in, last-out page replacement evicts the newest page.", "weak"),
])
def test_audit_acronym_equivalence_preserves_evidence(topic, passage, expected):
    source_id = uuid4()
    chunk = FusedChunk(
        chunk_id=uuid4(), source_id=source_id, source_name="Notes.pdf",
        workspace_id=uuid4(), owner_id="alice", text=passage,
        section_heading=None, content_type=ChunkContentType.TEXT,
        page_start=1, page_end=1, page_segments_json=[],
        extraction_method=ExtractionMethod.EMBEDDED, dense_rank=1, lexical_rank=1,
        rrf_score=2 / 61,
    )
    result = _topic_result(None, f"{topic} page replacement", [chunk], {source_id: DocType.NOTES}, 60)
    assert result["status"] == expected
    assert result["citations"][0]["excerpt"] == passage


@pytest.mark.parametrize("sentence,kind", [
    ("FIFO page replacement evicts the oldest page first.", "explanation"),
    ("In FIFO page replacement, when memory fills the oldest page leaves.", "explanation"),
    ("In FIFO page replacement, write operations do not change the insertion order", "explanation"),
    ("First-in, first-out page replacement evicts the oldest page first.", "explanation"),
    ("Explain the working of FIFO page replacement with a suitable example.", "question"),
    ("With a suitable example, explain FIFO page replacement", "question"),
])
def test_pdf_word_wrap_preserves_evidence(sentence, kind):
    terms = _terms("FIFO page replacement")
    for index, char in enumerate(sentence):
        if char == " ":
            wrapped = sentence[:index] + "\n" + sentence[index + 1:]
            assert _passage_evidence(wrapped, terms).kind == kind, wrapped


async def test_audit_retrieves_expanded_fifo_and_preserves_citation(audit_workspace):
    app, client, workspace, ids, _ = audit_workspace
    passage = "First-in, first-out page replacement evicts the oldest page."
    notes = await _add_source(
        app.state.phase1_store, workspace, "Expanded.pdf", texts=[passage], vectors=[QUERY_VECTOR],
    )
    url = f"/api/workspaces/{workspace.id}/curriculum-audit"
    accepted = await client.post(url, json=payload(ids["syllabus"], notes))
    audit = (await client.get(f"{url}/{accepted.json()['audit_id']}")).json()
    fifo = next(t for t in audit["topics"] if t["topic"] == "FIFO replacement")
    assert fifo["status"] == "covered"
    citation, = fifo["citations"]
    assert citation["source_id"] == str(notes)
    assert citation["excerpt"] == passage
    assert citation["evidence_kind"] == "explanation"
