from __future__ import annotations

import ssl
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings


def normalize_asyncpg_url(database_url: str) -> tuple[str, dict[str, Any]]:
    """
    Normalizes Neon/libpq Postgres URLs for asyncpg compatibility:
    - Rewrites postgresql:// or postgres:// to postgresql+asyncpg://
    - Translates sslmode=require/verify-ca/verify-full/disable into connect_args['ssl']
    - Strips unsupported libpq params such as channel_binding
    """
    url = database_url.strip()
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]
    elif url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://") :]

    parts = urlsplit(url)
    query_pairs = parse_qsl(parts.query, keep_blank_values=True)

    connect_args: dict[str, Any] = {}
    filtered_pairs: list[tuple[str, str]] = []

    for key, val in query_pairs:
        lower_key = key.lower()
        if lower_key == "sslmode":
            mode = val.lower()
            if mode == "disable":
                connect_args["ssl"] = False
            elif mode in {"require", "allow", "prefer"}:
                connect_args["ssl"] = True
            elif mode in {"verify-ca", "verify-full"}:
                connect_args["ssl"] = ssl.create_default_context()
        elif lower_key == "channel_binding":
            continue
        else:
            filtered_pairs.append((key, val))

    clean_url = urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            parts.path,
            urlencode(filtered_pairs),
            parts.fragment,
        )
    )
    return clean_url, connect_args


def create_engine_and_sessionmaker(
    settings: Settings,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    if not settings.database_url_str:
        raise RuntimeError("DATABASE_URL must be configured to initialize the async DB engine.")
    clean_url, connect_args = normalize_asyncpg_url(settings.database_url_str)
    engine = create_async_engine(
        clean_url,
        connect_args=connect_args,
        pool_pre_ping=True,
        hide_parameters=True,
        pool_size=5,
        max_overflow=5,
    )
    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    return engine, session_factory
