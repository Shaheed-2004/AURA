from __future__ import annotations

import asyncio
import json
import shutil
import time
from typing import Any
from uuid import UUID

import jwt
import pymupdf
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from jwt.algorithms import RSAAlgorithm

from app.core.auth import NeonAuthVerifier
from app.core.config import Settings
from app.db.models import ExtractionMethod, SourceStatus
from app.documents.ocr import OcrEngine, TesseractOcrEngine
from app.documents.pdf_extractor import OCR_PAGE_LIMIT_RECOVERY_MESSAGE, extract_pdf_pages
from app.main import create_app


class _StaticJWKSProvider:
    def __init__(self, jwks: dict[str, Any]) -> None:
        self._jwks = jwks

    async def get_jwks(self, *, force_refresh: bool = False) -> dict[str, Any]:
        return self._jwks


class _TrackingFakeOcrEngine:
    """Fake OCR engine that verifies Semaphore(1) concurrency limits and records calls."""

    def __init__(self, *, delay_seconds: float = 0.01) -> None:
        self.delay_seconds = delay_seconds
        self.active = 0
        self.max_active = 0
        self.calls = 0

    async def recognize(self, image_bytes: bytes, *, timeout_seconds: int) -> str:
        assert len(image_bytes) > 0
        assert timeout_seconds > 0
        self.calls += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.delay_seconds)
            return f"Scanned OCR lecture note content page call {self.calls} on virtual memory."
        finally:
            self.active -= 1


def _build_digital_pdf(page_count: int) -> bytes:
    doc = pymupdf.open()
    try:
        for i in range(1, page_count + 1):
            page = doc.new_page(width=595, height=842)
            page.insert_text(
                (50, 72),
                (
                    f"Chapter {i}: Operating Systems Process Scheduling and Memory Management.\n"
                    f"Page {i} contains sufficient embedded digital text for extraction without OCR."
                ),
                fontsize=11,
            )
        return doc.tobytes()
    finally:
        doc.close()


def _build_mixed_pdf(*, digital_pages: int, scanned_pages: int) -> bytes:
    doc = pymupdf.open()
    try:
        for i in range(1, digital_pages + 1):
            page = doc.new_page(width=595, height=842)
            page.insert_text(
                (50, 72),
                f"Embedded digital page {i}: Banker algorithm safe sequence and deadlock avoidance.",
                fontsize=11,
            )
        for _ in range(scanned_pages):
            # Blank page (< 40 embedded chars) forces OCR path
            doc.new_page(width=595, height=842)
        return doc.tobytes()
    finally:
        doc.close()


def _make_test_app(
    *, ocr_engine: OcrEngine | None = None
) -> tuple[Any, dict[str, str], Any]:
    rsa_priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_jwk = json.loads(RSAAlgorithm.to_jwk(rsa_priv.public_key()))
    rsa_jwk["kid"] = "rsa-key-1"
    rsa_jwk["use"] = "sig"

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="test",
        offline_demo_mode=True,
        neon_auth_issuer="https://auth.test.neon.tech",
        neon_auth_audience="aura-api",
        neon_auth_jwks_url="https://auth.test.neon.tech/.well-known/jwks.json",
    )
    verifier = NeonAuthVerifier(
        settings=settings,
        key_provider=_StaticJWKSProvider({"keys": [rsa_jwk]}),
    )
    fake_ocr = ocr_engine or _TrackingFakeOcrEngine()
    app = create_app(
        settings=settings,
        auth_verifier=verifier,
        ocr_engine=fake_ocr,
        ocr_semaphore=asyncio.Semaphore(1),
    )
    now = int(time.time())
    tok = jwt.encode(
        {
            "sub": "user-pdf-tester",
            "iss": settings.neon_auth_issuer,
            "aud": settings.neon_auth_audience,
            "iat": now,
            "exp": now + 600,
        },
        rsa_priv,
        algorithm="RS256",
        headers={"kid": "rsa-key-1"},
    )
    return app, {"Authorization": f"Bearer {tok}"}, fake_ocr


async def test_500_page_digital_pdf_succeeds_and_501_page_rejected() -> None:
    app, headers, fake_ocr = _make_test_app()
    transport = ASGITransport(app=app)

    pdf_500 = _build_digital_pdf(500)
    pdf_501 = _build_digital_pdf(501)

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        ws_id = (
            await client.post("/api/workspaces", json={"name": "Textbook"}, headers=headers)
        ).json()["id"]

        r_ok = await client.post(
            f"/api/workspaces/{ws_id}/sources",
            headers=headers,
            files={"file": ("textbook500.pdf", pdf_500, "application/pdf")},
            data={"doc_type": "notes"},
        )
        assert r_ok.status_code == 202
        src_id = r_ok.json()["id"]

        r_status = await client.get(
            f"/api/workspaces/{ws_id}/sources/{src_id}", headers=headers
        )
        assert r_status.status_code == 200
        body = r_status.json()
        assert body["status"] == "ready"
        assert body["total_pages"] == 500
        assert body["processed_pages"] == 500
        assert body["extraction_summary"] == {"embedded_pages": 500, "ocr_pages": 0}
        assert fake_ocr.calls == 0

        chunks = await app.state.phase1_store.list_source_chunks(
            UUID(ws_id), UUID(src_id), "user-pdf-tester"
        )
        assert len(chunks) > 0
        assert chunks[0].page_start == 1
        assert chunks[-1].page_end == 500
        assert all(c.extraction_method == ExtractionMethod.EMBEDDED for c in chunks)

        # 501 pages must fail with 413 PDF_PAGE_LIMIT_EXCEEDED
        r_over = await client.post(
            f"/api/workspaces/{ws_id}/sources",
            headers=headers,
            files={"file": ("textbook501.pdf", pdf_501, "application/pdf")},
        )
        assert r_over.status_code == 413
        assert r_over.json()["error"]["code"] == "PDF_PAGE_LIMIT_EXCEEDED"


async def test_mixed_pdf_within_ocr_cap_records_provenance_progress_and_semaphore() -> None:
    app, headers, fake_ocr = _make_test_app(ocr_engine=_TrackingFakeOcrEngine(delay_seconds=0.015))
    store = app.state.phase1_store

    # Spy on update_source_progress to verify incremental processed_pages progression
    observed_progress: list[tuple[int, int | None]] = []
    orig_update = store.update_source_progress

    async def _spy_update(source_id: UUID, **kwargs: Any) -> Any:
        res = await orig_update(source_id, **kwargs)
        if res is not None and kwargs.get("processed_pages") is not None:
            observed_progress.append((res.processed_pages, res.total_pages))
        return res

    store.update_source_progress = _spy_update

    mixed_pdf = _build_mixed_pdf(digital_pages=3, scanned_pages=4)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        ws_id = (
            await client.post("/api/workspaces", json={"name": "Mixed"}, headers=headers)
        ).json()["id"]

        r_up = await client.post(
            f"/api/workspaces/{ws_id}/sources",
            headers=headers,
            files={"file": ("mixed.pdf", mixed_pdf, "application/pdf")},
        )
        assert r_up.status_code == 202
        src_id = r_up.json()["id"]

        r_src = await client.get(
            f"/api/workspaces/{ws_id}/sources/{src_id}", headers=headers
        )
        body = r_src.json()
        assert body["status"] == "ready"
        assert body["total_pages"] == 7
        assert body["processed_pages"] == 7
        assert body["extraction_summary"] == {"embedded_pages": 3, "ocr_pages": 4}
        assert fake_ocr.calls == 4
        assert fake_ocr.max_active == 1

    # Verify live processed_pages increments happened per page
    assert (1, 7) in observed_progress
    assert (7, 7) in observed_progress

    chunks = await store.list_source_chunks(UUID(ws_id), UUID(src_id), "user-pdf-tester")
    assert any(c.extraction_method == ExtractionMethod.OCR for c in chunks)
    all_segments = [seg for c in chunks for seg in c.page_segments_json]
    assert {seg["page_number"] for seg in all_segments} == {1, 2, 3, 4, 5, 6, 7}

    # Also test Semaphore(1) across two concurrent ingestion jobs
    fake_ocr.max_active = 0
    ws = await store.create_workspace("user-pdf-tester", "Concurrent OCR")
    pdf_a = _build_mixed_pdf(digital_pages=1, scanned_pages=3)
    pdf_b = _build_mixed_pdf(digital_pages=1, scanned_pages=3)
    await app.state.object_storage.put_object("objects/a.pdf", pdf_a)
    await app.state.object_storage.put_object("objects/b.pdf", pdf_b)
    obj_a = (
        await store.acquire_or_create_stored_object(
            sha256="a" * 64, size_bytes=len(pdf_a), object_key="objects/a.pdf"
        )
    ).stored_object
    src_a = await store.mark_stored_object_ready_and_create_source(
        stored_object_id=obj_a.id,
        workspace_id=ws.id,
        owner_id="user-pdf-tester",
        filename="a.pdf",
        doc_type="notes",
    )
    obj_b = (
        await store.acquire_or_create_stored_object(
            sha256="b" * 64, size_bytes=len(pdf_b), object_key="objects/b.pdf"
        )
    ).stored_object
    src_b = await store.mark_stored_object_ready_and_create_source(
        stored_object_id=obj_b.id,
        workspace_id=ws.id,
        owner_id="user-pdf-tester",
        filename="b.pdf",
        doc_type="notes",
    )
    await asyncio.gather(
        app.state.ingestion_service.process_source_ingestion(src_a.id, expected_attempt=src_a.ingestion_attempt),
        app.state.ingestion_service.process_source_ingestion(src_b.id, expected_attempt=src_b.ingestion_attempt),
    )
    assert fake_ocr.max_active == 1


async def test_over_40_ocr_pages_fails_cleanly_with_zero_ocr_calls() -> None:
    app, headers, fake_ocr = _make_test_app()
    over_ocr_pdf = _build_mixed_pdf(digital_pages=1, scanned_pages=41)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        ws_id = (
            await client.post("/api/workspaces", json={"name": "Scanned"}, headers=headers)
        ).json()["id"]

        r_up = await client.post(
            f"/api/workspaces/{ws_id}/sources",
            headers=headers,
            files={"file": ("scanned41.pdf", over_ocr_pdf, "application/pdf")},
        )
        assert r_up.status_code == 202
        src_id = r_up.json()["id"]

        r_src = await client.get(
            f"/api/workspaces/{ws_id}/sources/{src_id}", headers=headers
        )
        body = r_src.json()
        assert body["status"] == SourceStatus.FAILED.value
        assert body["error_code"] == "OCR_PAGE_LIMIT_EXCEEDED"
        assert body["error_message"] == OCR_PAGE_LIMIT_RECOVERY_MESSAGE
        assert body["retryable"] is False
        assert fake_ocr.calls == 0

    chunks = await app.state.phase1_store.list_source_chunks(
        UUID(ws_id), UUID(src_id), "user-pdf-tester"
    )
    assert chunks == []


def _body_scan(header: bool, *, native_y: int = 45, caption: str = "", tiles: int = 1, overlap: bool = False) -> bytes:
    with pymupdf.open() as scan, pymupdf.open() as pdf:
        body = scan.new_page(width=500, height=600)
        body.insert_text((20, 100), "FIFO page replacement evicts the oldest loaded page.", fontsize=16)
        page = pdf.new_page(width=600, height=800)
        height = 600 / tiles
        for i in range(tiles):
            y = i * height
            tile = body.get_pixmap(matrix=pymupdf.Matrix(2, 2), clip=(0, y, 500, y + height))
            top = 100 if overlap else 100 + y
            page.insert_image((50, top, 550, top + height), pixmap=tile)
        if header:
            page.insert_text((40, native_y), "Department of Computer Science and Engineering - Lecture notes")
        if caption:
            page.insert_text((100, 550), caption)
        return pdf.tobytes()


@pytest.mark.parametrize("native_y,caption,expected_calls", [
    (45, "", 1), (765, "", 1), (400, "", 0),
    (45, "Fig. 1", 1), (765, "Figure 2.3", 1),
    (45, "FIFO\nQueue", 0),
    (45, "FIFO evicts the oldest page in memory.", 0),
])
async def test_image_with_native_margin_or_body(offline_settings, native_y, caption, expected_calls):
    engine = _TrackingFakeOcrEngine()
    result = await extract_pdf_pages(
        _body_scan(True, native_y=native_y, caption=caption), settings=offline_settings,
        ocr_engine=engine, ocr_semaphore=asyncio.Semaphore(1),
    )
    assert result.ocr_pages == engine.calls == expected_calls


@pytest.mark.parametrize("overlap,expected_calls", [(False, 1), (True, 0)])
async def test_tiled_scans_count_visible_area_once(offline_settings, overlap, expected_calls):
    engine = _TrackingFakeOcrEngine()
    result = await extract_pdf_pages(
        _body_scan(True, tiles=6, overlap=overlap), settings=offline_settings,
        ocr_engine=engine, ocr_semaphore=asyncio.Semaphore(1),
    )
    assert result.ocr_pages == engine.calls == expected_calls


async def test_scanned_body_answers_with_and_without_native_header() -> None:
    from tests.test_phase3_sse_qa import _frames, _payload

    if not shutil.which("tesseract"):
        pytest.skip("Requires local Tesseract")
    app, headers, _ = _make_test_app(ocr_engine=TesseractOcrEngine())
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", headers=headers,
    ) as client:
        ws = (await client.post("/api/workspaces", json={"name": "Scans"})).json()["id"]
        for header, caption, tiles in [
            (False, "", 1), (True, "", 1), (True, "Fig. 1", 1), (True, "", 6),
        ]:
            pdf = _body_scan(header, caption=caption, tiles=tiles)
            upload = await client.post(
                f"/api/workspaces/{ws}/sources",
                files={"file": (f"scan-{header}-{bool(caption)}-{tiles}.pdf", pdf, "application/pdf")},
                data={"doc_type": "notes"},
            )
            source = upload.json()["id"]
            events = _frames(await client.post(
                f"/api/workspaces/{ws}/questions",
                json={"question": "What does FIFO page replacement evict?",
                      "selected_source_ids": [source]},
            ))
            answer = "".join(data["text"] for name, data in events if name == "token")
            assert "oldest loaded page" in answer, (header, caption, events)
            citation, = _payload(events, "citations")["items"]
            assert citation["source_id"] == source
            assert citation["page_start"] == citation["page_end"] == 1
            assert citation["extraction_method"] == "ocr"
            assert "oldest loaded page" in citation["excerpt"]
