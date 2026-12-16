from __future__ import annotations

import uuid

from httpx import ASGITransport, AsyncClient

from app.core.config import DEMO_WORKSPACE_ID, Settings
from app.main import create_app


async def test_health_returns_strict_contract_without_internals(
    async_client: AsyncClient,
) -> None:
    res = await async_client.get("/api/health")
    assert res.status_code == 200
    body = res.json()
    assert set(body.keys()) == {"status", "version"}
    assert body["status"] == "ok"
    assert isinstance(body["version"], str) and body["version"]
    uuid.UUID(res.headers["X-Request-ID"])


async def test_demo_session_contract_and_cors_headers(
    async_client: AsyncClient,
) -> None:
    res = await async_client.get(
        "/api/demo/session",
        headers={"Origin": "http://localhost:3000"},
    )
    assert res.status_code == 200
    assert res.headers["access-control-allow-origin"] == "http://localhost:3000"
    exposed = {
        h.strip() for h in res.headers["access-control-expose-headers"].split(",")
    }
    assert {
        "Accept-Ranges",
        "Content-Range",
        "Content-Length",
        "ETag",
        "Retry-After",
    }.issubset(exposed)

    body = res.json()
    assert body["demo"] is True
    assert body["read_only"] is True
    assert body["persistent_chat"] is False
    assert body["workspace"]["id"] == DEMO_WORKSPACE_ID


async def test_cors_rejects_unlisted_origin(async_client: AsyncClient) -> None:
    res = await async_client.get(
        "/api/health",
        headers={"Origin": "https://evil.example.com"},
    )
    assert res.status_code == 200
    assert "access-control-allow-origin" not in res.headers


async def test_404_uses_contract_error_envelope(async_client: AsyncClient) -> None:
    res = await async_client.get("/api/does-not-exist")
    assert res.status_code == 404
    body = res.json()
    assert set(body.keys()) == {"error"}
    err = body["error"]
    assert err["code"] == "NOT_FOUND"
    assert err["retryable"] is False
    uuid.UUID(err["request_id"])


async def test_unhandled_500_hides_stack_trace_and_uses_contract_envelope(
    offline_settings: Settings,
) -> None:
    app = create_app(settings=offline_settings)

    @app.get("/api/_test_boom")
    async def _boom() -> dict[str, str]:
        raise RuntimeError("sensitive internal secret=xyz123")

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get(
            "/api/_test_boom",
            headers={"Origin": "http://localhost:3000"},
        )

    assert res.status_code == 500
    assert res.headers["access-control-allow-origin"] == "http://localhost:3000"
    uuid.UUID(res.headers["X-Request-ID"])
    body = res.json()
    assert body["error"]["code"] == "INTERNAL_SERVER_ERROR"
    assert body["error"]["retryable"] is True
    assert "xyz123" not in res.text
    assert "Traceback" not in res.text
    uuid.UUID(body["error"]["request_id"])
