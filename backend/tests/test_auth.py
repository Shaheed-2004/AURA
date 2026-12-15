from __future__ import annotations

import json
import time
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from httpx import ASGITransport, AsyncClient
from jwt.algorithms import OKPAlgorithm, RSAAlgorithm

from app.core.auth import NeonAuthVerifier
from app.core.config import RESERVED_DEMO_OWNER_ID, Settings
from app.main import create_app


class StaticJWKSProvider:
    def __init__(self, jwks: dict[str, Any]) -> None:
        self._jwks = jwks

    async def get_jwks(self, *, force_refresh: bool = False) -> dict[str, Any]:
        return self._jwks


@pytest.fixture
def jwt_test_kit() -> dict[str, Any]:
    rsa_priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_jwk = json.loads(RSAAlgorithm.to_jwk(rsa_priv.public_key()))
    rsa_jwk["kid"] = "rsa-key-1"
    rsa_jwk["use"] = "sig"

    ed_priv = ed25519.Ed25519PrivateKey.generate()
    ed_jwk = json.loads(OKPAlgorithm.to_jwk(ed_priv.public_key()))
    ed_jwk["kid"] = "ed-key-1"
    ed_jwk["use"] = "sig"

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
        key_provider=StaticJWKSProvider({"keys": [rsa_jwk, ed_jwk]}),
    )
    app = create_app(settings=settings, auth_verifier=verifier)
    return {
        "app": app,
        "rsa_priv": rsa_priv,
        "ed_priv": ed_priv,
        "issuer": settings.neon_auth_issuer,
        "audience": settings.neon_auth_audience,
    }


def _sign_token(
    *,
    private_key: Any,
    alg: str,
    kid: str,
    sub: str,
    issuer: str,
    audience: str,
    exp_offset: int = 300,
    email: str | None = "student@makaut.ac.in",
) -> str:
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": sub,
        "iss": issuer,
        "aud": audience,
        "iat": now,
        "exp": now + exp_offset,
    }
    if email is not None:
        payload["email"] = email
    return jwt.encode(payload, private_key, algorithm=alg, headers={"kid": kid})


async def test_auth_session_missing_token_returns_401(
    jwt_test_kit: dict[str, Any],
) -> None:
    transport = ASGITransport(app=jwt_test_kit["app"])
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get("/api/auth/session")
    assert res.status_code == 401
    assert res.json()["error"]["code"] == "AUTH_REQUIRED"


async def test_auth_session_accepts_valid_rs256_and_eddsa_tokens(
    jwt_test_kit: dict[str, Any],
) -> None:
    rsa_token = _sign_token(
        private_key=jwt_test_kit["rsa_priv"],
        alg="RS256",
        kid="rsa-key-1",
        sub="user-rsa-123",
        issuer=jwt_test_kit["issuer"],
        audience=jwt_test_kit["audience"],
    )
    ed_token = _sign_token(
        private_key=jwt_test_kit["ed_priv"],
        alg="EdDSA",
        kid="ed-key-1",
        sub="user-ed-456",
        issuer=jwt_test_kit["issuer"],
        audience=jwt_test_kit["audience"],
        email=None,
    )

    transport = ASGITransport(app=jwt_test_kit["app"])
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        r1 = await client.get(
            "/api/auth/session", headers={"Authorization": f"Bearer {rsa_token}"}
        )
        r2 = await client.get(
            "/api/auth/session", headers={"Authorization": f"Bearer {ed_token}"}
        )

    assert r1.status_code == 200
    assert r1.json() == {"user": {"id": "user-rsa-123", "email": "student@makaut.ac.in"}}
    assert r2.status_code == 200
    assert r2.json() == {"user": {"id": "user-ed-456", "email": None}}


async def test_auth_session_rejects_reserved_demo_subject(
    jwt_test_kit: dict[str, Any],
) -> None:
    demo_token = _sign_token(
        private_key=jwt_test_kit["rsa_priv"],
        alg="RS256",
        kid="rsa-key-1",
        sub=RESERVED_DEMO_OWNER_ID,
        issuer=jwt_test_kit["issuer"],
        audience=jwt_test_kit["audience"],
    )
    transport = ASGITransport(app=jwt_test_kit["app"])
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get(
            "/api/auth/session", headers={"Authorization": f"Bearer {demo_token}"}
        )
    assert res.status_code == 401
    assert res.json()["error"]["code"] == "INVALID_AUTH_SUBJECT"


async def test_auth_session_rejects_expired_wrong_aud_and_alg_none(
    jwt_test_kit: dict[str, Any],
) -> None:
    expired = _sign_token(
        private_key=jwt_test_kit["rsa_priv"],
        alg="RS256",
        kid="rsa-key-1",
        sub="user-1",
        issuer=jwt_test_kit["issuer"],
        audience=jwt_test_kit["audience"],
        exp_offset=-60,
    )
    wrong_aud = _sign_token(
        private_key=jwt_test_kit["rsa_priv"],
        alg="RS256",
        kid="rsa-key-1",
        sub="user-1",
        issuer=jwt_test_kit["issuer"],
        audience="different-audience",
    )
    alg_none = jwt.encode(
        {
            "sub": "user-1",
            "iss": jwt_test_kit["issuer"],
            "aud": jwt_test_kit["audience"],
            "exp": int(time.time()) + 300,
        },
        "",
        algorithm="none",
    )

    transport = ASGITransport(app=jwt_test_kit["app"])
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        for bad in (expired, wrong_aud, alg_none, "not-even-a-jwt"):
            res = await client.get(
                "/api/auth/session", headers={"Authorization": f"Bearer {bad}"}
            )
            assert res.status_code == 401
            assert res.json()["error"]["code"] == "INVALID_AUTH_TOKEN"


async def test_invalid_key_use_is_rejected(jwt_test_kit):
    public = jwt_test_kit["rsa_priv"].public_key()
    key = dict(json.loads(RSAAlgorithm.to_jwk(public)), use="enc", kid="wrong-use")
    verifier = NeonAuthVerifier(
        jwt_test_kit["app"].state.settings, StaticJWKSProvider({"keys": [key]})
    )
    token = _sign_token(
        private_key=jwt_test_kit["rsa_priv"], alg="RS256", kid="wrong-use",
        sub="fixture", issuer=jwt_test_kit["issuer"], audience=jwt_test_kit["audience"],
    )
    from app.core.errors import AppError

    with pytest.raises(AppError) as exc:
        await verifier.verify_token(token)
    assert exc.value.status_code == 401
