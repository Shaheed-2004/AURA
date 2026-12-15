from __future__ import annotations

from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.rate_limit import InMemorySlidingWindowRateLimiter
from app.main import create_app


async def test_ip_rate_limit_returns_429_and_retry_after() -> None:
    now = 1000.0
    limiter = InMemorySlidingWindowRateLimiter(clock=lambda: now)
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="test",
        offline_demo_mode=True,
        rate_limit_ip_per_minute=2,
    )
    app = create_app(settings=settings, rate_limiter=limiter)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        r1 = await client.get("/api/demo/session", headers={"X-Forwarded-For": "203.0.113.1"})
        r2 = await client.get("/api/demo/session", headers={"X-Forwarded-For": "203.0.113.1"})
        r3 = await client.get("/api/demo/session", headers={"X-Forwarded-For": "203.0.113.1"})
        r_other = await client.get(
            "/api/demo/session", headers={"X-Forwarded-For": "203.0.113.2"}
        )

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r3.status_code == 429
    assert int(r3.headers["Retry-After"]) >= 1
    body = r3.json()
    assert body["error"]["code"] == "RATE_LIMITED"
    assert body["error"]["retryable"] is True
    assert r_other.status_code == 200


async def test_untrusted_client_cannot_spoof_xff_to_bypass_ip_rate_limit() -> None:
    now = 1000.0
    limiter = InMemorySlidingWindowRateLimiter(clock=lambda: now)
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="test",
        offline_demo_mode=True,
        trusted_proxy_hosts="10.0.0.1",
        rate_limit_ip_per_minute=1,
    )
    app = create_app(settings=settings, rate_limiter=limiter)
    transport = ASGITransport(app=app, client=("198.51.100.10", 54321))

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        r1 = await client.get("/api/demo/session", headers={"X-Forwarded-For": "203.0.113.1"})
        r2 = await client.get("/api/demo/session", headers={"X-Forwarded-For": "203.0.113.2"})

    assert r1.status_code == 200
    assert r2.status_code == 429
    assert int(r2.headers["Retry-After"]) >= 1
    assert r2.json()["error"]["code"] == "RATE_LIMITED"


async def test_trusted_proxy_uses_rightmost_untrusted_xff_hop() -> None:
    now = 1000.0
    limiter = InMemorySlidingWindowRateLimiter(clock=lambda: now)
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="test",
        offline_demo_mode=True,
        rate_limit_ip_per_minute=1,
    )
    app = create_app(settings=settings, rate_limiter=limiter)
    transport = ASGITransport(app=app, client=("testclient", 50000))

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        r1 = await client.get(
            "/api/demo/session",
            headers={"X-Forwarded-For": "198.51.100.1, 203.0.113.99"},
        )
        r2 = await client.get(
            "/api/demo/session",
            headers={"X-Forwarded-For": "198.51.100.2, 203.0.113.99"},
        )

    assert r1.status_code == 200
    assert r2.status_code == 429
    assert int(r2.headers["Retry-After"]) >= 1
    assert r2.json()["error"]["code"] == "RATE_LIMITED"


async def test_azure_ingress_uses_only_the_appended_ip(offline_settings):
    settings = offline_settings.model_copy(update={
        "trusted_proxy_hosts": "azure-container-apps",
        "rate_limit_ip_per_minute": 1,
    })
    transport = ASGITransport(app=create_app(settings), client=("10.2.3.4", 81))
    async with AsyncClient(transport=transport, base_url="https://test") as client:
        for prefix, peer, status in [
            ("203.0.113.1", "2001:db8::1", 200),
            ("203.0.113.2", "2001:db8:0::1", 429),
            ("203.0.113.2", "2001:db8::2", 200),
        ]:
            response = await client.get(
                "/api/demo/session", headers={"X-Forwarded-For": f"{prefix}, {peer}"}
            )
            assert response.status_code == status
