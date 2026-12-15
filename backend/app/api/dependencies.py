from __future__ import annotations

from collections.abc import AsyncIterator
from ipaddress import ip_address
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import AuthenticatedUser, NeonAuthVerifier
from app.core.config import Settings
from app.core.errors import AppError
from app.core.rate_limit import RateLimiter
from app.repositories.protocols import Phase1Store
from app.services.demo_seed import seed_offline_demo_corpus
from app.services.ingestion import IngestionService
from app.storage.protocol import ObjectStorage


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_rate_limiter(request: Request) -> RateLimiter:
    return request.app.state.rate_limiter


def get_auth_verifier(request: Request) -> NeonAuthVerifier:
    return request.app.state.auth_verifier


def get_object_storage(request: Request) -> ObjectStorage:
    return request.app.state.object_storage


def get_phase1_store(request: Request) -> Phase1Store:
    return request.app.state.phase1_store


def get_ingestion_service(request: Request) -> IngestionService:
    return request.app.state.ingestion_service


async def ensure_demo_seeded(request: Request) -> None:
    """Idempotently seed offline demo fixtures on first request when lifespan did not run."""
    settings: Settings = request.app.state.settings
    if not settings.offline_demo_mode or getattr(request.app.state, "demo_seeded", False):
        return
    lock = request.app.state.demo_seed_lock
    async with lock:
        if not getattr(request.app.state, "demo_seeded", False):
            await seed_offline_demo_corpus(
                store=request.app.state.phase1_store,
                object_storage=request.app.state.object_storage,
                settings=settings,
            )
            request.app.state.demo_seeded = True


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    session_factory = getattr(request.app.state, "session_factory", None)
    if session_factory is None:
        raise AppError(
            status_code=503,
            code="DATABASE_UNAVAILABLE",
            message="Database session is unavailable in OFFLINE_DEMO_MODE.",
            retryable=False,
        )
    async with session_factory() as session:
        yield session


def _extract_client_ip(request: Request, settings: Settings) -> str:
    client_host = request.client.host if request.client and request.client.host else None
    trusted_proxies = set(settings.trusted_proxy_hosts_list)
    if "azure-container-apps" in trusted_proxies:
        # Only enable behind ACA HTTP ingress. Azure appends the last address.
        forwarded = request.headers.getlist("x-forwarded-for")
        if forwarded:
            try:
                return str(ip_address(forwarded[-1].rsplit(",", 1)[-1].strip()))
            except ValueError:
                pass
        return client_host or "unknown"
    if client_host and client_host in trusted_proxies:
        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            hops = [part.strip() for part in forwarded.split(",") if part.strip()]
            for hop in reversed(hops):
                if hop not in trusted_proxies:
                    return hop
            if hops:
                return hops[0]
    if client_host:
        return client_host
    return "unknown"


async def enforce_ip_rate_limit(
    request: Request,
    settings: Annotated[Settings, Depends(get_app_settings)],
    limiter: Annotated[RateLimiter, Depends(get_rate_limiter)],
) -> None:
    client_ip = _extract_client_ip(request, settings)
    result = await limiter.check(
        f"ip:{client_ip}",
        limit=settings.rate_limit_ip_per_minute,
        window_seconds=60,
    )
    if not result.allowed:
        raise AppError(
            status_code=429,
            code="RATE_LIMITED",
            message="Too many requests from this IP. Please retry later.",
            retryable=True,
            headers={"Retry-After": str(result.retry_after_seconds)},
        )


def _extract_bearer_token(authorization: str) -> str:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AppError(
            status_code=401,
            code="INVALID_AUTH_HEADER",
            message="Authorization header must use Bearer scheme.",
        )
    return token.strip()


async def get_current_user(
    verifier: Annotated[NeonAuthVerifier, Depends(get_auth_verifier)],
    authorization: Annotated[str | None, Header()] = None,
) -> AuthenticatedUser:
    if not authorization:
        raise AppError(
            status_code=401,
            code="AUTH_REQUIRED",
            message="Missing Authorization bearer token.",
        )
    return await verifier.verify_token(_extract_bearer_token(authorization))


async def get_optional_current_user(
    verifier: Annotated[NeonAuthVerifier, Depends(get_auth_verifier)],
    authorization: Annotated[str | None, Header()] = None,
) -> AuthenticatedUser | None:
    if not authorization:
        return None
    return await verifier.verify_token(_extract_bearer_token(authorization))


async def enforce_user_rate_limit(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    limiter: Annotated[RateLimiter, Depends(get_rate_limiter)],
) -> AuthenticatedUser:
    result = await limiter.check(
        f"user:{user.owner_id}",
        limit=settings.rate_limit_user_per_minute,
        window_seconds=60,
    )
    if not result.allowed:
        raise AppError(
            status_code=429,
            code="RATE_LIMITED",
            message="Too many requests for this account. Please retry later.",
            retryable=True,
            headers={"Retry-After": str(result.retry_after_seconds)},
        )
    return user


async def enforce_upload_rate_limit(
    user: Annotated[AuthenticatedUser, Depends(enforce_user_rate_limit)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    limiter: Annotated[RateLimiter, Depends(get_rate_limiter)],
) -> AuthenticatedUser:
    result = await limiter.check(
        f"upload:{user.owner_id}",
        limit=settings.rate_limit_uploads_per_hour,
        window_seconds=3600,
    )
    if not result.allowed:
        raise AppError(
            status_code=429,
            code="RATE_LIMITED",
            message="Hourly upload rate limit exceeded. Please retry later.",
            retryable=True,
            headers={"Retry-After": str(result.retry_after_seconds)},
        )
    return user


async def enforce_workspace_read_rate_limit(
    request: Request,
    workspace_id: UUID,
    user: Annotated[AuthenticatedUser | None, Depends(get_optional_current_user)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    limiter: Annotated[RateLimiter, Depends(get_rate_limiter)],
) -> AuthenticatedUser | None:
    if workspace_id == UUID(settings.demo_workspace_id) or user is None:
        client_ip = _extract_client_ip(request, settings)
        result = await limiter.check(
            f"ip:{client_ip}",
            limit=settings.rate_limit_ip_per_minute,
            window_seconds=60,
        )
        msg = "Too many requests from this IP. Please retry later."
    else:
        result = await limiter.check(
            f"user:{user.owner_id}",
            limit=settings.rate_limit_user_per_minute,
            window_seconds=60,
        )
        msg = "Too many requests for this account. Please retry later."

    if not result.allowed:
        raise AppError(
            status_code=429,
            code="RATE_LIMITED",
            message=msg,
            retryable=True,
            headers={"Retry-After": str(result.retry_after_seconds)},
        )
    return user
