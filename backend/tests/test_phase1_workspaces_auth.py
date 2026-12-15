from __future__ import annotations

import json
import time
from typing import Any

import jwt
import pymupdf
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from jwt.algorithms import RSAAlgorithm

from app.core.auth import NeonAuthVerifier
from app.core.config import DEMO_WORKSPACE_ID, Settings
from app.main import create_app
from app.services.demo_seed import DEMO_NOTES_SOURCE_ID


class _StaticJWKSProvider:
    def __init__(self, jwks: dict[str, Any]) -> None:
        self._jwks = jwks

    async def get_jwks(self, *, force_refresh: bool = False) -> dict[str, Any]:
        return self._jwks


def _make_auth_app() -> tuple[Any, Any, str, str]:
    rsa_priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_jwk = json.loads(RSAAlgorithm.to_jwk(rsa_priv.public_key()))
    rsa_jwk["kid"] = "rsa-key-1"
    rsa_jwk["use"] = "sig"

    issuer = "https://auth.test.neon.tech"
    audience = "aura-api"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="test",
        offline_demo_mode=True,
        neon_auth_issuer=issuer,
        neon_auth_audience=audience,
        neon_auth_jwks_url="https://auth.test.neon.tech/.well-known/jwks.json",
    )
    verifier = NeonAuthVerifier(
        settings=settings,
        key_provider=_StaticJWKSProvider({"keys": [rsa_jwk]}),
    )
    app = create_app(settings=settings, auth_verifier=verifier)
    return app, rsa_priv, issuer, audience


def _token(priv: Any, issuer: str, audience: str, sub: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": sub,
            "iss": issuer,
            "aud": audience,
            "iat": now,
            "exp": now + 600,
        },
        priv,
        algorithm="RS256",
        headers={"kid": "rsa-key-1"},
    )


def _tiny_pdf() -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((50, 72), "Operating Systems notes page 1 with enough embedded text.")
    data = doc.tobytes()
    doc.close()
    return data


@pytest.fixture
def auth_kit() -> dict[str, Any]:
    app, priv, issuer, audience = _make_auth_app()
    return {
        "app": app,
        "user_a": _token(priv, issuer, audience, "user-alice"),
        "user_b": _token(priv, issuer, audience, "user-bob"),
    }


async def test_workspace_crud_and_name_validation(auth_kit: dict[str, Any]) -> None:
    transport = ASGITransport(app=auth_kit["app"])
    headers_a = {"Authorization": f"Bearer {auth_kit['user_a']}"}

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Empty list initially (demo excluded)
        r_list = await client.get("/api/workspaces", headers=headers_a)
        assert r_list.status_code == 200
        assert r_list.json() == {"items": []}

        # Invalid whitespace / too long names rejected
        r_blank = await client.post("/api/workspaces", json={"name": "   "}, headers=headers_a)
        assert r_blank.status_code == 422
        r_long = await client.post("/api/workspaces", json={"name": "x" * 121}, headers=headers_a)
        assert r_long.status_code == 422

        # Create workspace
        r_create = await client.post(
            "/api/workspaces", json={"name": "  CS701 Notes  "}, headers=headers_a
        )
        assert r_create.status_code == 201
        ws = r_create.json()
        assert ws["name"] == "CS701 Notes"
        assert ws["is_demo"] is False
        assert ws["source_count"] == 0
        assert ws["storage_used_bytes"] == 0
        ws_id = ws["id"]

        # Get single & list
        r_get = await client.get(f"/api/workspaces/{ws_id}", headers=headers_a)
        assert r_get.status_code == 200
        assert r_get.json()["id"] == ws_id

        r_list2 = await client.get("/api/workspaces", headers=headers_a)
        assert len(r_list2.json()["items"]) == 1

        # Rename
        r_patch = await client.patch(
            f"/api/workspaces/{ws_id}",
            json={"name": "CS701 Exam Prep"},
            headers=headers_a,
        )
        assert r_patch.status_code == 200
        assert r_patch.json()["name"] == "CS701 Exam Prep"

        # Delete
        r_del = await client.delete(f"/api/workspaces/{ws_id}", headers=headers_a)
        assert r_del.status_code == 204

        r_after = await client.get(f"/api/workspaces/{ws_id}", headers=headers_a)
        assert r_after.status_code == 404


async def test_cross_user_isolation_returns_404_across_workspaces_sources_and_file(
    auth_kit: dict[str, Any],
) -> None:
    transport = ASGITransport(app=auth_kit["app"])
    headers_a = {"Authorization": f"Bearer {auth_kit['user_a']}"}
    headers_b = {"Authorization": f"Bearer {auth_kit['user_b']}"}

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        r_ws = await client.post(
            "/api/workspaces", json={"name": "Alice Workspace"}, headers=headers_a
        )
        ws_id = r_ws.json()["id"]

        r_up = await client.post(
            f"/api/workspaces/{ws_id}/sources",
            headers=headers_a,
            files={"file": ("notes.pdf", _tiny_pdf(), "application/pdf")},
            data={"doc_type": "notes"},
        )
        assert r_up.status_code == 202
        src_id = r_up.json()["id"]

        # Bob cannot access workspace, sources, retry, delete, or file (404, no existence leak)
        assert (await client.get(f"/api/workspaces/{ws_id}", headers=headers_b)).status_code == 404
        assert (
            await client.patch(
                f"/api/workspaces/{ws_id}", json={"name": "Hack"}, headers=headers_b
            )
        ).status_code == 404
        assert (
            await client.delete(f"/api/workspaces/{ws_id}", headers=headers_b)
        ).status_code == 404
        assert (
            await client.get(f"/api/workspaces/{ws_id}/sources", headers=headers_b)
        ).status_code == 404
        assert (
            await client.get(f"/api/workspaces/{ws_id}/sources/{src_id}", headers=headers_b)
        ).status_code == 404
        assert (
            await client.get(
                f"/api/workspaces/{ws_id}/sources/{src_id}/file", headers=headers_b
            )
        ).status_code == 404
        assert (
            await client.post(
                f"/api/workspaces/{ws_id}/sources/{src_id}/retry", headers=headers_b
            )
        ).status_code == 404
        assert (
            await client.delete(
                f"/api/workspaces/{ws_id}/sources/{src_id}", headers=headers_b
            )
        ).status_code == 404
        assert (
            await client.post(
                f"/api/workspaces/{ws_id}/sources",
                headers=headers_b,
                files={"file": ("hack.pdf", _tiny_pdf(), "application/pdf")},
            )
        ).status_code == 404

        # Unauthenticated cannot access Alice's workspace or file
        assert (await client.get(f"/api/workspaces/{ws_id}")).status_code == 404
        assert (
            await client.get(f"/api/workspaces/{ws_id}/sources/{src_id}/file")
        ).status_code == 404


async def test_demo_workspace_is_public_read_only_and_forbids_mutations(
    auth_kit: dict[str, Any],
) -> None:
    transport = ASGITransport(app=auth_kit["app"])
    headers_a = {"Authorization": f"Bearer {auth_kit['user_a']}"}
    demo_src_id = str(DEMO_NOTES_SOURCE_ID)

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Unauthenticated reads succeed on demo workspace
        r_ws = await client.get(f"/api/workspaces/{DEMO_WORKSPACE_ID}")
        assert r_ws.status_code == 200
        assert r_ws.json()["is_demo"] is True
        assert r_ws.json()["source_count"] == 2

        r_list = await client.get(f"/api/workspaces/{DEMO_WORKSPACE_ID}/sources")
        assert r_list.status_code == 200
        assert len(r_list.json()["items"]) == 2

        r_src = await client.get(
            f"/api/workspaces/{DEMO_WORKSPACE_ID}/sources/{demo_src_id}"
        )
        assert r_src.status_code == 200
        assert r_src.json()["status"] == "ready"

        r_file = await client.get(
            f"/api/workspaces/{DEMO_WORKSPACE_ID}/sources/{demo_src_id}/file"
        )
        assert r_file.status_code == 200
        assert r_file.content.startswith(b"%PDF-")

        # Authenticated mutations on demo workspace are forbidden (403 DEMO_READ_ONLY)
        for res in (
            await client.patch(
                f"/api/workspaces/{DEMO_WORKSPACE_ID}",
                json={"name": "Mutated"},
                headers=headers_a,
            ),
            await client.delete(
                f"/api/workspaces/{DEMO_WORKSPACE_ID}", headers=headers_a
            ),
            await client.post(
                f"/api/workspaces/{DEMO_WORKSPACE_ID}/sources",
                headers=headers_a,
                files={"file": ("x.pdf", _tiny_pdf(), "application/pdf")},
            ),
            await client.post(
                f"/api/workspaces/{DEMO_WORKSPACE_ID}/sources/{demo_src_id}/retry",
                headers=headers_a,
            ),
            await client.delete(
                f"/api/workspaces/{DEMO_WORKSPACE_ID}/sources/{demo_src_id}",
                headers=headers_a,
            ),
        ):
            assert res.status_code == 403
            assert res.json()["error"]["code"] == "DEMO_READ_ONLY"
