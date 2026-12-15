from __future__ import annotations

import hashlib
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import jwt
import pymupdf
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from jwt.algorithms import RSAAlgorithm

from app.core.auth import NeonAuthVerifier
from app.core.config import Settings
from app.db.models import DocType, SourceStatus
from app.main import create_app
from app.repositories.memory import InMemoryPhase1Store
from app.services.watchdog import run_startup_reconciliation, run_watchdog_once
from app.storage.memory import InMemoryObjectStorage


class _StaticJWKSProvider:
    def __init__(self, jwks: dict[str, Any]) -> None:
        self._jwks = jwks

    async def get_jwks(self, *, force_refresh: bool = False) -> dict[str, Any]:
        return self._jwks


def _valid_pdf(text: str = "CS701 Operating Systems lecture notes on scheduling.") -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((50, 72), text)
    raw = doc.tobytes()
    doc.close()
    return raw


def _setup_app() -> tuple[Any, dict[str, str], InMemoryPhase1Store, InMemoryObjectStorage, Settings]:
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
        ingestion_stale_timeout_seconds=300,
    )
    verifier = NeonAuthVerifier(
        settings=settings,
        key_provider=_StaticJWKSProvider({"keys": [rsa_jwk]}),
    )
    store = InMemoryPhase1Store()
    storage = InMemoryObjectStorage()
    app = create_app(
        settings=settings,
        auth_verifier=verifier,
        phase1_store=store,
        object_storage=storage,
    )
    now = int(time.time())
    tok = jwt.encode(
        {
            "sub": "user-watchdog",
            "iss": settings.neon_auth_issuer,
            "aud": settings.neon_auth_audience,
            "iat": now,
            "exp": now + 600,
        },
        rsa_priv,
        algorithm="RS256",
        headers={"kid": "rsa-key-1"},
    )
    return app, {"Authorization": f"Bearer {tok}"}, store, storage, settings


async def test_retryable_vs_non_retryable_failed_source() -> None:
    app, headers, store, _storage, _ = _setup_app()
    transport = ASGITransport(app=app)
    pdf_bytes = _valid_pdf()

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        ws_id = (
            await client.post("/api/workspaces", json={"name": "Retry WS"}, headers=headers)
        ).json()["id"]

        r_up = await client.post(
            f"/api/workspaces/{ws_id}/sources",
            headers=headers,
            files={"file": ("retry.pdf", pdf_bytes, "application/pdf")},
        )
        assert r_up.status_code == 202
        src_id = UUID(r_up.json()["id"])

        # Simulate a retryable failure (e.g. stale timeout)
        await store.update_source_progress(
            src_id,
            expected_attempt=(await store.get_source_by_id(src_id)).ingestion_attempt,
            status=SourceStatus.FAILED,
            error_code="INGESTION_STALE_TIMEOUT",
            error_message="Stalled",
            retryable=True,
        )
        r_retry = await client.post(
            f"/api/workspaces/{ws_id}/sources/{src_id}/retry", headers=headers
        )
        assert r_retry.status_code == 202
        r_after = await client.get(
            f"/api/workspaces/{ws_id}/sources/{src_id}", headers=headers
        )
        assert r_after.json()["status"] == "ready"

        # Simulate a non-retryable failure (e.g. OCR_PAGE_LIMIT_EXCEEDED) -> 409
        await store.update_source_progress(
            src_id,
            expected_attempt=(await store.get_source_by_id(src_id)).ingestion_attempt,
            status=SourceStatus.FAILED,
            error_code="OCR_PAGE_LIMIT_EXCEEDED",
            error_message="Too many scanned pages",
            retryable=False,
        )
        r_non_retry = await client.post(
            f"/api/workspaces/{ws_id}/sources/{src_id}/retry", headers=headers
        )
        assert r_non_retry.status_code == 409
        assert r_non_retry.json()["error"]["code"] == "SOURCE_NOT_RETRYABLE"


async def test_watchdog_measures_heartbeat_age_not_total_duration() -> None:
    _app, _, store, storage, settings = _setup_app()
    ws = await store.create_workspace("user-watchdog", "Watchdog")

    now = datetime.now(UTC)

    async def _seed_src(sha: str, status: SourceStatus, created_ago_s: int, hb_ago_s: int) -> UUID:
        pdf = _valid_pdf(f"Doc {sha}")
        key = f"objects/{sha[:2]}/{sha}.pdf"
        await storage.put_object(key, pdf)
        obj = (
            await store.acquire_or_create_stored_object(
                sha256=sha, size_bytes=len(pdf), object_key=key
            )
        ).stored_object
        src = await store.mark_stored_object_ready_and_create_source(
            stored_object_id=obj.id,
            workspace_id=ws.id,
            owner_id="user-watchdog",
            filename=f"{sha[:6]}.pdf",
            doc_type=DocType.NOTES,
        )
        store._sources[src.id]["status"] = status
        store._sources[src.id]["created_at"] = now - timedelta(seconds=created_ago_s)
        store._sources[src.id]["heartbeat_at"] = now - timedelta(seconds=hb_ago_s)
        return src.id

    stalled_parsing = await _seed_src("1" * 64, SourceStatus.PARSING, 400, 310)
    stalled_indexing = await _seed_src("2" * 64, SourceStatus.INDEXING, 400, 305)
    # Created 900s ago (long-running legitimate 500-page PDF), but fresh heartbeat 50s ago!
    healthy_long_job = await _seed_src("3" * 64, SourceStatus.PARSING, 900, 50)

    stalled_count, _ = await run_watchdog_once(store, settings, storage, now=now)
    assert stalled_count == 2

    s1 = await store.get_source_by_id(stalled_parsing)
    s2 = await store.get_source_by_id(stalled_indexing)
    s3 = await store.get_source_by_id(healthy_long_job)

    assert s1 is not None and s1.status == SourceStatus.FAILED
    assert s1.error_code == "INGESTION_STALE_TIMEOUT"
    assert s1.retryable is True

    assert s2 is not None and s2.status == SourceStatus.FAILED
    assert s2.error_code == "INGESTION_STALE_TIMEOUT"
    assert s2.retryable is True

    assert s3 is not None and s3.status == SourceStatus.PARSING


async def test_startup_reconciliation_marks_interrupted_and_cleans_deleting() -> None:
    _app, _, store, storage, _ = _setup_app()
    ws = await store.create_workspace("user-watchdog", "Startup")

    async def _seed(sha: str, status: SourceStatus) -> UUID:
        pdf = _valid_pdf(f"Doc {sha}")
        key = f"objects/{sha[:2]}/{sha}.pdf"
        await storage.put_object(key, pdf)
        obj = (
            await store.acquire_or_create_stored_object(
                sha256=sha, size_bytes=len(pdf), object_key=key
            )
        ).stored_object
        src = await store.mark_stored_object_ready_and_create_source(
            stored_object_id=obj.id,
            workspace_id=ws.id,
            owner_id="user-watchdog",
            filename=f"{sha[:6]}.pdf",
            doc_type=DocType.NOTES,
        )
        store._sources[src.id]["status"] = status
        return src.id

    s_pending = await _seed("a" * 64, SourceStatus.PENDING)
    s_parsing = await _seed("b" * 64, SourceStatus.PARSING)
    s_indexing = await _seed("c" * 64, SourceStatus.INDEXING)
    s_deleting = await _seed("d" * 64, SourceStatus.DELETING)

    interrupted_count, cleaned_count = await run_startup_reconciliation(store, storage)
    assert interrupted_count == 3
    assert cleaned_count == 1

    for sid in (s_pending, s_parsing, s_indexing):
        rec = await store.get_source_by_id(sid)
        assert rec is not None
        assert rec.status == SourceStatus.FAILED
        assert rec.error_code == "INGESTION_INTERRUPTED"
        assert rec.retryable is True

    assert await store.get_source_by_id(s_deleting) is None
    assert not await storage.has_object(f"objects/{'d' * 2}/{'d' * 64}.pdf")


async def test_startup_reconciliation_cleans_orphaned_uploading_objects_for_reupload() -> None:
    app, headers, store, storage, _ = _setup_app()
    pdf = _valid_pdf("Orphaned upload recovery test document with enough text.")
    sha256 = hashlib.sha256(pdf).hexdigest()
    object_key = f"objects/{sha256[:2]}/{sha256}.pdf"

    # Simulate a crash mid-upload: bytes landed in object storage and row is stuck in 'uploading' with ref_count=0
    await storage.put_object(object_key, pdf)
    acquired = await store.acquire_or_create_stored_object(
        sha256=sha256,
        size_bytes=len(pdf),
        object_key=object_key,
    )
    assert acquired.already_existed is False
    assert acquired.stored_object.state == "uploading"
    assert acquired.stored_object.ref_count == 0

    interrupted_count, cleaned_count = await run_startup_reconciliation(store, storage)
    assert interrupted_count == 0
    assert cleaned_count == 1
    assert await store.get_stored_object(acquired.stored_object.id) is None
    assert not await storage.has_object(object_key)

    # Same PDF digest can now be uploaded cleanly without hanging on 'uploading'
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        ws_id = (
            await client.post("/api/workspaces", json={"name": "Recovery"}, headers=headers)
        ).json()["id"]
        res = await client.post(
            f"/api/workspaces/{ws_id}/sources",
            headers=headers,
            files={"file": ("recovered.pdf", pdf, "application/pdf")},
        )
        assert res.status_code == 202
        src_id = UUID(res.json()["id"])
        status_res = await client.get(
            f"/api/workspaces/{ws_id}/sources/{src_id}", headers=headers
        )
        assert status_res.status_code == 200
        assert status_res.json()["status"] == "ready"
        assert await storage.has_object(object_key)
