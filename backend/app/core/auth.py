from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
import jwt
from jwt import InvalidTokenError, PyJWK

from app.core.config import RESERVED_DEMO_OWNER_ID, Settings
from app.core.errors import AppError

ALLOWED_JWT_ALGORITHMS = frozenset(
    {"RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "EdDSA"}
)


@dataclass(frozen=True)
class AuthenticatedUser:
    owner_id: str
    email: str | None = None


class JWKSKeyProvider(Protocol):
    """Retrieves JWK dictionaries from Neon Auth JWKS endpoint (mockable in tests)."""

    async def get_jwks(self, *, force_refresh: bool = False) -> dict[str, Any]: ...


class HttpJWKSKeyProvider:
    """Async cached JWKS fetcher using httpx with TTL and cache-miss refresh."""

    def __init__(
        self,
        jwks_url: str,
        *,
        ttl_seconds: int = 300,
        timeout_seconds: float = 5.0,
    ) -> None:
        self._jwks_url = jwks_url
        self._ttl_seconds = ttl_seconds
        self._timeout_seconds = timeout_seconds
        self._cached_jwks: dict[str, Any] | None = None
        self._cached_at: float = 0.0
        self._lock = asyncio.Lock()

    async def get_jwks(self, *, force_refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if (
            not force_refresh
            and self._cached_jwks is not None
            and (now - self._cached_at) < self._ttl_seconds
        ):
            return self._cached_jwks

        async with self._lock:
            # Bound unknown-kid refreshes even when many requests miss concurrently.
            now = time.monotonic()
            if self._cached_jwks is not None and now - self._cached_at < 10:
                return self._cached_jwks
            if (
                not force_refresh
                and self._cached_jwks is not None
                and (now - self._cached_at) < self._ttl_seconds
            ):
                return self._cached_jwks

            try:
                async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                    response = await client.get(self._jwks_url)
                    response.raise_for_status()
                    data = response.json()
            except Exception as exc:
                raise AppError(
                    status_code=503,
                    code="AUTH_JWKS_UNAVAILABLE",
                    message="Unable to verify authentication keys right now.",
                    retryable=True,
                ) from exc

            if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
                raise AppError(
                    status_code=503,
                    code="AUTH_JWKS_INVALID",
                    message="Authentication key set is malformed.",
                    retryable=True,
                )

            self._cached_jwks = data
            self._cached_at = time.monotonic()
            return data


class NeonAuthVerifier:
    """Validates Neon Auth Bearer JWTs against JWKS, issuer, audience, expiry, and subject rules."""

    def __init__(
        self,
        settings: Settings,
        key_provider: JWKSKeyProvider | None = None,
    ) -> None:
        self._settings = settings
        if key_provider is not None:
            self._key_provider: JWKSKeyProvider | None = key_provider
        elif not settings.offline_demo_mode and settings.neon_auth_jwks_url:
            self._key_provider = HttpJWKSKeyProvider(settings.neon_auth_jwks_url)
        else:
            self._key_provider = None

    @staticmethod
    def _select_jwk(jwks: dict[str, Any], kid: str | None) -> dict[str, Any] | None:
        keys = jwks.get("keys", [])
        if not isinstance(keys, list) or not keys:
            return None
        if kid:
            for item in keys:
                if isinstance(item, dict) and item.get("kid") == kid:
                    return item
            return None
        if len(keys) == 1 and isinstance(keys[0], dict):
            return keys[0]
        return None

    async def verify_token(self, token: str) -> AuthenticatedUser:
        if not token or len(token) > 16384 or not token.strip():
            raise AppError(
                status_code=401,
                code="AUTH_REQUIRED",
                message="Authentication bearer token is required.",
            )

        if self._key_provider is None:
            raise AppError(
                status_code=401,
                code="AUTH_NOT_CONFIGURED",
                message="Neon Auth verification is not configured in this mode.",
            )

        try:
            header = jwt.get_unverified_header(token)
        except InvalidTokenError as exc:
            raise AppError(
                status_code=401,
                code="INVALID_AUTH_TOKEN",
                message="Invalid or malformed authentication token.",
            ) from exc

        alg = header.get("alg")
        if not isinstance(alg, str) or alg not in ALLOWED_JWT_ALGORITHMS:
            raise AppError(
                status_code=401,
                code="INVALID_AUTH_TOKEN",
                message="Unsupported token signing algorithm.",
            )

        kid = header.get("kid")
        jwks = await self._key_provider.get_jwks(force_refresh=False)
        jwk_dict = self._select_jwk(jwks, kid if isinstance(kid, str) else None)
        if jwk_dict is None:
            jwks = await self._key_provider.get_jwks(force_refresh=True)
            jwk_dict = self._select_jwk(jwks, kid if isinstance(kid, str) else None)

        if (jwk_dict is None or jwk_dict.get("use", "sig") != "sig"
                or jwk_dict.get("alg", alg) != alg):
            raise AppError(
                status_code=401,
                code="INVALID_AUTH_TOKEN",
                message="Unable to match token signing key.",
            )

        try:
            signing_key = PyJWK.from_dict(jwk_dict).key
            claims = jwt.decode(
                token,
                key=signing_key,
                algorithms=[alg],
                issuer=self._settings.neon_auth_issuer,
                audience=self._settings.neon_auth_audience,
                options={
                    "require": ["sub", "exp"],
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_iss": bool(self._settings.neon_auth_issuer),
                    "verify_aud": bool(self._settings.neon_auth_audience),
                },
            )
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError) as exc:
            raise AppError(
                status_code=401,
                code="INVALID_AUTH_TOKEN",
                message="Authentication token is invalid or expired.",
            ) from exc

        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub.strip():
            raise AppError(
                status_code=401,
                code="INVALID_AUTH_TOKEN",
                message="Authentication token is missing a valid subject.",
            )

        sub = sub.strip()
        if sub == RESERVED_DEMO_OWNER_ID:
            raise AppError(
                status_code=401,
                code="INVALID_AUTH_SUBJECT",
                message="Authenticated subject is reserved and cannot be used.",
            )

        raw_email = claims.get("email")
        email = raw_email if isinstance(raw_email, str) and raw_email.strip() else None
        return AuthenticatedUser(owner_id=sub, email=email)
