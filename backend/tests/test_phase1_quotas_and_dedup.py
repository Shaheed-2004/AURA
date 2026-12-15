from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from uuid import UUID

import jwt
import pymupdf
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from jwt.algorithms import RSAAlgorithm

from app.core.auth import NeonAuthVerifier
from app.core.config import Settings
from app.main import create_app
from app.repositories.memory import InMemoryPhase1Store
from app.storage.memory import InMemoryObjectStorage


class _StaticJWKSProvider:
    def __init__(self, jwks: dict[str, Any]) -> None:
        self._jwks = jwks

    async def get_jwks(self, *, force_refresh: bool = False) -> dict[str, Any]:
        return self._jwks


class _SlowPutObjectStorage(InMemoryObjectStorage):
    """Adds a brief async yield during put_object to exercise concurrent upload races."""

    async def put_object(
        self,
        key: str,
        data: Any,
        *,
        content_type: str = "application/pdf",
    ) -> Any:
        await asyncio.sleep(0.03)
        return await super().put_object(key, data, content_type=content_type)


def _valid_pdf(text: str = "Sample MAKAUT CS701 Operating Systems lecture notes.") -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((50, 72), text)
    raw = doc.tobytes()
    doc.close()
    return raw


def _padded_valid_pdf(target_bytes: int) -> bytes:
    base = _valid_pdf("Large valid coursework PDF for logical storage quota testing.")
    if len(base) >= target_bytes:
        return base
    pad_len = target_bytes - len(base) - 2
    return base + b"\n%" + (b"x" * pad_len)


def _setup_app(**setting_overrides: Any) -> tuple[Any, Any, str, str, InMemoryPhase1Store, InMemoryObjectStorage]:
    rsa_priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_jwk = json.loads(RSAAlgorithm.to_jwk(rsa_priv.public_key()))
    rsa_jwk["kid"] = "rsa-key-1"
    rsa_jwk["use"] = "sig"

    defaults: dict[str, Any] = {
        "_env_file": None,
        "app_env": "test",
        "offline_demo_mode": True,
        "neon_auth_issuer": "https://auth.test.neon.tech",
        "neon_auth_audience": "aura-api",
        "neon_auth_jwks_url": "https://auth.test.neon.tech/.well-known/jwks.json",
        "rate_limit_user_per_minute": 100,
        "rate_limit_uploads_per_hour": 100,
    }
    defaults.update(setting_overrides)
    settings = Settings(**defaults)
    verifier = NeonAuthVerifier(
        settings=settings,
        key_provider=_StaticJWKSProvider({"keys": [rsa_jwk]}),
    )
    store = InMemoryPhase1Store()
    storage = _SlowPutObjectStorage()
    app = create_app(
        settings=settings,
        auth_verifier=verifier,
        phase1_store=store,
        object_storage=storage,
    )
    return app, rsa_priv, settings.neon_auth_issuer or "", settings.neon_auth_audience or "", store, storage


def _auth_header(priv: Any, iss: str, aud: str, sub: str) -> dict[str, str]:
    now = int(time.time())
    tok = jwt.encode(
        {"sub": sub, "iss": iss, "aud": aud, "iat": now, "exp": now + 600},
        priv,
        algorithm="RS256",
        headers={"kid": "rsa-key-1"},
    )
    return {"Authorization": f"Bearer {tok}"}


async def test_upload_validation_and_40mb_size_cap() -> None:
    app, priv, iss, aud, _, _ = _setup_app()
    headers = _auth_header(priv, iss, aud, "user-val")
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        ws_id = (
            await client.post("/api/workspaces", json={"name": "Val"}, headers=headers)
        ).json()["id"]

        # Non-PDF extension
        r_ext = await client.post(
            f"/api/workspaces/{ws_id}/sources",
            headers=headers,
            files={"file": ("notes.txt", b"hello", "text/plain")},
        )
        assert r_ext.status_code == 422
        assert r_ext.json()["error"]["code"] == "INVALID_FILE_TYPE"

        # Empty PDF
        r_empty = await client.post(
            f"/api/workspaces/{ws_id}/sources",
            headers=headers,
            files={"file": ("empty.pdf", b"", "application/pdf")},
        )
        assert r_empty.status_code == 422
        assert r_empty.json()["error"]["code"] == "INVALID_FILE_TYPE"

        # Corrupt / non-PDF bytes with .pdf extension
        r_corrupt = await client.post(
            f"/api/workspaces/{ws_id}/sources",
            headers=headers,
            files={"file": ("bad.pdf", b"NOT_A_PDF_HEADER", "application/pdf")},
        )
        assert r_corrupt.status_code == 422
        assert r_corrupt.json()["error"]["code"] == "INVALID_PDF"

        # Over 40 MB upload rejected with 413 FILE_TOO_LARGE
        oversize = b"%PDF-1.4\n" + (b"0" * (40 * 1024 * 1024))
        r_big = await client.post(
            f"/api/workspaces/{ws_id}/sources",
            headers=headers,
            files={"file": ("huge.pdf", oversize, "application/pdf")},
        )
        assert r_big.status_code == 413
        assert r_big.json()["error"]["code"] == "FILE_TOO_LARGE"


async def test_user_source_quota_and_logical_storage_quota_on_dedup() -> None:
    app, priv, iss, aud, _, _storage = _setup_app()
    headers = _auth_header(priv, iss, aud, "user-quota")
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        ws1 = (
            await client.post("/api/workspaces", json={"name": "WS1"}, headers=headers)
        ).json()["id"]
        ws2 = (
            await client.post("/api/workspaces", json={"name": "WS2"}, headers=headers)
        ).json()["id"]

        # Upload 10 distinct small sources across 2 workspaces (10-source user quota)
        for i in range(10):
            target_ws = ws1 if i < 5 else ws2
            r = await client.post(
                f"/api/workspaces/{target_ws}/sources",
                headers=headers,
                files={
                    "file": (
                        f"doc_{i}.pdf",
                        _valid_pdf(f"Unique doc {i} with enough text for embedding."),
                        "application/pdf",
                    )
                },
            )
            assert r.status_code == 202

        # 11th source fails across workspaces with USER_SOURCE_QUOTA_EXCEEDED
        r_11 = await client.post(
            f"/api/workspaces/{ws1}/sources",
            headers=headers,
            files={"file": ("doc_10.pdf", _valid_pdf("Eleventh doc"), "application/pdf")},
        )
        assert r_11.status_code == 422
        assert r_11.json()["error"]["code"] == "USER_SOURCE_QUOTA_EXCEEDED"

    # Separate user testing 100 MB logical storage quota even when deduplicated
    headers_store = _auth_header(priv, iss, aud, "user-storage-quota")
    large_valid = _padded_valid_pdf(35 * 1024 * 1024)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        ws_big = (
            await client.post("/api/workspaces", json={"name": "Big"}, headers=headers_store)
        ).json()["id"]

        r1 = await client.post(
            f"/api/workspaces/{ws_big}/sources",
            headers=headers_store,
            files={"file": ("part1.pdf", large_valid, "application/pdf")},
        )
        r2 = await client.post(
            f"/api/workspaces/{ws_big}/sources",
            headers=headers_store,
            files={"file": ("part2.pdf", large_valid, "application/pdf")},
        )
        assert r1.status_code == 202
        assert r2.status_code == 202

        # 3rd identical 35 MB PDF -> 105 MB logical > 100 MB even though stored once physically
        r3 = await client.post(
            f"/api/workspaces/{ws_big}/sources",
            headers=headers_store,
            files={"file": ("part3.pdf", large_valid, "application/pdf")},
        )
        assert r3.status_code == 422
        assert r3.json()["error"]["code"] == "USER_STORAGE_QUOTA_EXCEEDED"


async def test_circuit_breakers_and_hourly_upload_rate_limit() -> None:
    # 1) Global object storage circuit breaker
    app_obj, priv, iss, aud, _, _ = _setup_app(
        max_global_object_storage_mb=1,
        max_upload_mb=1,
        max_user_storage_mb=10,
    )
    headers = _auth_header(priv, iss, aud, "user-cb")
    transport_obj = ASGITransport(app=app_obj)
    pdf_700k = _padded_valid_pdf(700 * 1024)

    async with AsyncClient(transport=transport_obj, base_url="http://testserver") as client:
        ws_id = (
            await client.post("/api/workspaces", json={"name": "CB"}, headers=headers)
        ).json()["id"]
        r1 = await client.post(
            f"/api/workspaces/{ws_id}/sources",
            headers=headers,
            files={"file": ("a.pdf", pdf_700k, "application/pdf")},
        )
        assert r1.status_code == 202

        pdf_700k_b = _padded_valid_pdf(700 * 1024 + 50)
        r2 = await client.post(
            f"/api/workspaces/{ws_id}/sources",
            headers=headers,
            files={"file": ("b.pdf", pdf_700k_b, "application/pdf")},
        )
        assert r2.status_code == 503
        assert r2.json()["error"]["code"] == "GLOBAL_STORAGE_LIMIT_REACHED"

    # 2) Global DB usage circuit breaker
    app_db, priv2, iss2, aud2, store_db, _ = _setup_app(max_global_db_usage_mb=10)
    store_db.simulated_db_usage_bytes = 10 * 1024 * 1024
    headers_db = _auth_header(priv2, iss2, aud2, "user-db")
    transport_db = ASGITransport(app=app_db)

    async with AsyncClient(transport=transport_db, base_url="http://testserver") as client:
        ws_id = (
            await client.post("/api/workspaces", json={"name": "DB"}, headers=headers_db)
        ).json()["id"]
        r_db = await client.post(
            f"/api/workspaces/{ws_id}/sources",
            headers=headers_db,
            files={"file": ("a.pdf", _valid_pdf(), "application/pdf")},
        )
        assert r_db.status_code == 503
        assert r_db.json()["error"]["code"] == "GLOBAL_DB_LIMIT_REACHED"

    # 3) Per-user hourly upload rate limit (independent of MAX_USER_SOURCES)
    app_rl, priv3, iss3, aud3, _, _ = _setup_app(rate_limit_uploads_per_hour=2)
    headers_rl = _auth_header(priv3, iss3, aud3, "user-rl")
    transport_rl = ASGITransport(app=app_rl)

    async with AsyncClient(transport=transport_rl, base_url="http://testserver") as client:
        ws_id = (
            await client.post("/api/workspaces", json={"name": "RL"}, headers=headers_rl)
        ).json()["id"]
        for i in range(2):
            res = await client.post(
                f"/api/workspaces/{ws_id}/sources",
                headers=headers_rl,
                files={"file": (f"u{i}.pdf", _valid_pdf(f"Doc {i}"), "application/pdf")},
            )
            assert res.status_code == 202
        res_3 = await client.post(
            f"/api/workspaces/{ws_id}/sources",
            headers=headers_rl,
            files={"file": ("u2.pdf", _valid_pdf("Doc 2"), "application/pdf")},
        )
        assert res_3.status_code == 429
        assert res_3.json()["error"]["code"] == "RATE_LIMITED"
        assert int(res_3.headers["Retry-After"]) >= 1


async def test_dedup_concurrent_upload_race_and_reference_counted_deletion() -> None:
    app, priv, iss, aud, store, storage = _setup_app()
    headers_a = _auth_header(priv, iss, aud, "user-race-a")
    headers_b = _auth_header(priv, iss, aud, "user-race-b")
    shared_pdf = _valid_pdf("Shared Operating Systems lecture notes across two users.")
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        ws_a = (
            await client.post("/api/workspaces", json={"name": "A"}, headers=headers_a)
        ).json()["id"]
        ws_b = (
            await client.post("/api/workspaces", json={"name": "B"}, headers=headers_b)
        ).json()["id"]

        # Trigger demo seeding first so we measure only user upload put_calls / object_count
        await client.get(f"/api/workspaces/{ws_a}", headers=headers_a)
        puts_before = storage.put_calls
        objects_before = await storage.object_count()

        # Concurrent duplicate uploads across two users/workspaces
        res_a, res_b = await asyncio.gather(
            client.post(
                f"/api/workspaces/{ws_a}/sources",
                headers=headers_a,
                files={"file": ("shared_a.pdf", shared_pdf, "application/pdf")},
            ),
            client.post(
                f"/api/workspaces/{ws_b}/sources",
                headers=headers_b,
                files={"file": ("shared_b.pdf", shared_pdf, "application/pdf")},
            ),
        )
        assert res_a.status_code == 202
        assert res_b.status_code == 202
        src_a_id = UUID(res_a.json()["id"])
        src_b_id = UUID(res_b.json()["id"])

        # Only ONE physical object stored for the concurrent uploads
        assert storage.put_calls - puts_before == 1
        assert (await storage.object_count()) - objects_before == 1

        src_a = await store.get_source_by_id(src_a_id)
        src_b = await store.get_source_by_id(src_b_id)
        assert src_a is not None and src_b is not None
        assert src_a.stored_object_id == src_b.stored_object_id

        obj = await store.get_stored_object(src_a.stored_object_id)
        assert obj is not None
        assert obj.ref_count == 2
        assert obj.state == "ready"

        # Delete first source -> chunks removed, ref_count == 1, remote object preserved
        del_a = await client.delete(
            f"/api/workspaces/{ws_a}/sources/{src_a_id}", headers=headers_a
        )
        assert del_a.status_code == 202
        assert del_a.json() == {"id": str(src_a_id), "status": "deleting"}

        assert await store.list_source_chunks(UUID(ws_a), src_a_id, "user-race-a") == []
        obj_after_a = await store.get_stored_object(src_a.stored_object_id)
        assert obj_after_a is not None
        assert obj_after_a.ref_count == 1
        assert await storage.has_object(src_a.object_key)

        # Delete second source via workspace cascade -> ref_count == 0, remote object deleted
        del_ws_b = await client.delete(f"/api/workspaces/{ws_b}", headers=headers_b)
        assert del_ws_b.status_code == 204
        assert not await storage.has_object(src_a.object_key)
        assert await storage.object_count() == objects_before
        assert await store.get_stored_object(src_a.stored_object_id) is None
