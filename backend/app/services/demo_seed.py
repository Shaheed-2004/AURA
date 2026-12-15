from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from textwrap import fill
from uuid import UUID

import pymupdf

from app.core.config import RESERVED_DEMO_OWNER_ID, Settings
from app.db.models import DocType, ExtractionMethod
from app.documents.chunker import chunk_extracted_pages
from app.documents.pdf_extractor import ExtractedPage, run_in_pymupdf_thread
from app.embeddings.offline_provider import DeterministicOfflineEmbeddingProvider
from app.embeddings.protocol import EmbeddingProvider
from app.repositories.protocols import DemoSeedSourceSpec, Phase1Store
from app.retrieval.service import HybridRetrievalService
from app.services.curriculum_audit import ALGORITHM_VERSION, CurriculumAuditService
from app.storage.protocol import ObjectStorage

DEMO_SYLLABUS_SOURCE_ID = UUID("00000000-0000-4000-8000-000000000101")
DEMO_AUDIT_ID = UUID("00000000-0000-4000-8000-000000000201")
DEMO_NOTES_SOURCE_ID = UUID("00000000-0000-4000-8000-000000000102")


def _build_pdf_bytes(title: str, pages_text: list[str]) -> bytes:
    doc = pymupdf.open()
    try:
        for idx, body in enumerate(pages_text, start=1):
            page = doc.new_page(width=595, height=842)
            text_block = f"{title}\nPage {idx}\n\n{body}"
            wrapped = "\n".join(fill(line, width=76) for line in text_block.split("\n"))
            page.insert_text((50, 72), wrapped, fontsize=11)
        return doc.tobytes(no_new_id=True)
    finally:
        doc.close()


async def _make_demo_source_spec(
    provider: EmbeddingProvider,
    *,
    source_id: UUID,
    filename: str,
    doc_type: DocType,
    title: str,
    page_bodies: list[str],
) -> tuple[DemoSeedSourceSpec, bytes]:
    pdf_bytes = await run_in_pymupdf_thread(_build_pdf_bytes, title, page_bodies)
    sha256 = hashlib.sha256(pdf_bytes).hexdigest()
    object_key = f"objects/{sha256[:2]}/{sha256}.pdf"
    extracted_pages = [
        ExtractedPage(
            page_number=idx,
            text=f"{title}\nPage {idx}\n\n{body}",
            extraction_method=ExtractionMethod.EMBEDDED,
        )
        for idx, body in enumerate(page_bodies, start=1)
    ]
    chunks = chunk_extracted_pages(extracted_pages)
    vectors = await provider.embed_texts([chunk.text for chunk in chunks])
    spec = DemoSeedSourceSpec(
        source_id=source_id,
        filename=filename,
        doc_type=doc_type,
        sha256=sha256,
        object_key=object_key,
        size_bytes=len(pdf_bytes),
        total_pages=len(page_bodies),
        extraction_summary={"embedded_pages": len(page_bodies), "ocr_pages": 0},
        chunks=[
            replace(chunk, embedding=vector)
            for chunk, vector in zip(chunks, vectors, strict=True)
        ],
    )
    return spec, pdf_bytes


async def seed_offline_demo_corpus(
    *,
    store: Phase1Store,
    object_storage: ObjectStorage,
    settings: Settings,
) -> None:
    """Seed the read-only demo workspace and two lightweight academic PDFs in offline mode."""
    provider = DeterministicOfflineEmbeddingProvider(settings.embedding_dimensions)
    await seed_demo_corpus(store=store, object_storage=object_storage, settings=settings,
                           provider=provider)


async def seed_demo_corpus(
    *, store: Phase1Store, object_storage: ObjectStorage, settings: Settings,
    provider: EmbeddingProvider,
) -> None:
    syllabus_spec, syllabus_pdf = await _make_demo_source_spec(
        provider,
        source_id=DEMO_SYLLABUS_SOURCE_ID,
        filename="CS701_Syllabus_2026.pdf",
        doc_type=DocType.SYLLABUS,
        title="CS701 Operating Systems & Algorithms Syllabus (2026)",
        page_bodies=[
            (
                "Module 1: Process Management and CPU Scheduling\n"
                "Process states, PCB, context switching, FCFS, SJF, Round Robin, and "
                "Multilevel Feedback Queue scheduling; turnaround and waiting time analysis."
            ),
            (
                "Module 2: Deadlocks, Memory Management, and Virtual Memory\n"
                "Banker's algorithm for deadlock avoidance, paging, segmentation, TLB, "
                "page replacement policies (FIFO, LRU, Optimal), and Belady's anomaly."
            ),
        ],
    )
    notes_spec, notes_pdf = await _make_demo_source_spec(
        provider,
        source_id=DEMO_NOTES_SOURCE_ID,
        filename="OS_Algorithms_Lecture_Notes.pdf",
        doc_type=DocType.NOTES,
        title="Operating Systems & Algorithms Lecture Notes",
        page_bodies=[
            (
                "1.1 CPU Scheduling Overview\n"
                "The short-term scheduler selects a ready process for CPU execution. "
                "Shortest Job First (SJF) minimizes average waiting time for a given set of processes, "
                "while Round Robin uses a fixed time quantum q to guarantee fair response times."
            ),
            (
                "1.2 Virtual Memory and Page Replacement\n"
                "When a page fault occurs, the operating system loads the missing page from backing store. "
                "Belady's anomaly occurs when increasing the number of page frames increases "
                "page faults under FIFO replacement. "
                "Least Recently Used (LRU) approximates Optimal replacement using recent access history "
                "and avoids Belady's anomaly because it is a stack algorithm."
            ),
            (
                "1.3 Deadlock Avoidance with Banker's Algorithm\n"
                "A state is safe if there exists a safe sequence of processes such that each process "
                "can satisfy its maximum resource needs from currently available plus previously held resources."
            ),
        ],
    )

    await object_storage.put_object(
        syllabus_spec.object_key, syllabus_pdf, content_type="application/pdf"
    )
    await object_storage.put_object(
        notes_spec.object_key, notes_pdf, content_type="application/pdf"
    )

    await store.seed_demo_workspace(
        workspace_id=UUID(settings.demo_workspace_id),
        workspace_name=settings.demo_workspace_name,
        sources=[syllabus_spec, notes_spec],
    )

    workspace_id = UUID(settings.demo_workspace_id)
    comparisons = [DEMO_NOTES_SOURCE_ID]
    audit = CurriculumAuditService(
        store=store, rrf_k=settings.rrf_k,
        retrieval_service=HybridRetrievalService(
            store=store, embedding_provider=provider, settings=settings,
        ),
    )
    result = await audit.analyze(
        workspace_id, RESERVED_DEMO_OWNER_ID, DEMO_SYLLABUS_SOURCE_ID,
        comparisons, allow_demo=True,
    )
    await store.seed_demo_audit(
        audit_id=DEMO_AUDIT_ID, workspace_id=workspace_id,
        syllabus_source_id=DEMO_SYLLABUS_SOURCE_ID, comparison_source_ids=comparisons,
        algorithm_version=ALGORITHM_VERSION, result_json=result,
    )


async def seed_live_demo() -> None:
    """Explicit deployment step. Never invoke paid/provider work at startup."""
    from app.db.session import create_engine_and_sessionmaker
    from app.embeddings.google_provider import GoogleEmbeddingProvider
    from app.repositories.postgres import PostgresPhase1Store
    from app.storage.s3_adapter import S3CompatibleStorageAdapter

    settings = Settings()
    if settings.offline_demo_mode:
        raise RuntimeError("Live demo seeding requires a live configuration.")
    engine, sessions = create_engine_and_sessionmaker(settings)
    try:
        store = PostgresPhase1Store(sessions)
        workspace = UUID(settings.demo_workspace_id)
        existing = await store.get_curriculum_audit(
            workspace, DEMO_AUDIT_ID, RESERVED_DEMO_OWNER_ID, allow_demo=True,
        )
        if existing and existing.status == "ready" and existing.algorithm_version == ALGORITHM_VERSION:
            return
        await seed_demo_corpus(
            store=store, object_storage=S3CompatibleStorageAdapter.from_settings(settings),
            settings=settings, provider=GoogleEmbeddingProvider.from_settings(settings),
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(seed_live_demo())
