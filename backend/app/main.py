from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.router import api_router
from app.core.auth import NeonAuthVerifier
from app.core.config import Settings, get_settings
from app.core.errors import build_error_response, get_request_id, register_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import RequestIDMiddleware
from app.core.rate_limit import InMemorySlidingWindowRateLimiter, RateLimiter
from app.db.session import create_engine_and_sessionmaker
from app.documents.ocr import OcrEngine, TesseractOcrEngine, get_ocr_semaphore
from app.embeddings.google_provider import GoogleEmbeddingProvider
from app.embeddings.indexer import EmbeddingChunkIndexer
from app.embeddings.offline_provider import DeterministicOfflineEmbeddingProvider
from app.embeddings.protocol import EmbeddingProvider
from app.providers.protocol import WebSearchLLMProvider
from app.providers.router import FailoverLLMRouter
from app.providers.web_search import build_web_search_provider
from app.repositories.memory import InMemoryPhase1Store
from app.repositories.postgres import PostgresPhase1Store
from app.repositories.protocols import Phase1Store
from app.retrieval.service import HybridRetrievalService
from app.services.curriculum_audit import CurriculumAuditService
from app.services.demo_seed import seed_offline_demo_corpus
from app.services.ingestion import ChunkIndexer, IngestionService
from app.services.qa_service import QAService
from app.services.watchdog import run_startup_reconciliation, watchdog_loop
from app.storage.memory import InMemoryObjectStorage
from app.storage.protocol import ObjectStorage
from app.storage.s3_adapter import S3CompatibleStorageAdapter

logger = logging.getLogger("aura.errors")


class UnhandledExceptionMiddleware:
    """Pure ASGI middleware catching unhandled exceptions inside CORSMiddleware."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            if response_started:
                raise
            request = Request(scope, receive=receive)
            request_id = get_request_id(request)
            logger.exception("Unhandled server error request_id=%s", request_id)
            response = build_error_response(
                request=request,
                status_code=500,
                code="INTERNAL_SERVER_ERROR",
                message="An unexpected error occurred.",
                retryable=True,
            )
            await response(scope, receive, send)


def create_app(
    settings: Settings | None = None,
    *,
    rate_limiter: RateLimiter | None = None,
    auth_verifier: NeonAuthVerifier | None = None,
    object_storage: ObjectStorage | None = None,
    phase1_store: Phase1Store | None = None,
    ocr_engine: OcrEngine | None = None,
    ocr_semaphore: asyncio.Semaphore | None = None,
    chunk_indexer: ChunkIndexer | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    retrieval_service: HybridRetrievalService | None = None,
    llm_router: FailoverLLMRouter | None = None,
    web_search_provider: WebSearchLLMProvider | None = None,
    qa_service: QAService | None = None,
    enable_watchdog: bool | None = None,
) -> FastAPI:
    resolved_settings = settings or get_settings()
    configure_logging(resolved_settings.log_level)

    if embedding_provider is not None:
        resolved_provider = embedding_provider
    elif resolved_settings.offline_demo_mode:
        resolved_provider = DeterministicOfflineEmbeddingProvider(
            resolved_settings.embedding_dimensions
        )
    else:
        resolved_provider = GoogleEmbeddingProvider.from_settings(resolved_settings)

    engine = None
    session_factory = None
    if not resolved_settings.offline_demo_mode and resolved_settings.database_url_str:
        engine, session_factory = create_engine_and_sessionmaker(resolved_settings)

    if object_storage is not None:
        resolved_storage: ObjectStorage = object_storage
    elif resolved_settings.offline_demo_mode:
        resolved_storage = InMemoryObjectStorage()
    else:
        resolved_storage = S3CompatibleStorageAdapter.from_settings(resolved_settings)

    if phase1_store is not None:
        resolved_store: Phase1Store = phase1_store
    elif session_factory is not None:
        resolved_store = PostgresPhase1Store(
            session_factory, max_user_sources=resolved_settings.max_user_sources,
            max_user_bytes=resolved_settings.max_user_storage_mb * 1024**2,
        )
    else:
        resolved_store = InMemoryPhase1Store()

    resolved_ocr_engine: OcrEngine = ocr_engine or TesseractOcrEngine()
    resolved_ocr_semaphore = ocr_semaphore or get_ocr_semaphore()
    resolved_indexer = chunk_indexer or EmbeddingChunkIndexer(
        store=resolved_store, embedding_provider=resolved_provider, settings=resolved_settings
    )
    resolved_retrieval = retrieval_service or HybridRetrievalService(
        store=resolved_store, embedding_provider=resolved_provider, settings=resolved_settings
    )
    resolved_llm = (
        FailoverLLMRouter.from_settings(resolved_settings)
        if resolved_settings.offline_demo_mode or llm_router is None else llm_router
    )
    resolved_web_search = None
    if not resolved_settings.offline_demo_mode:
        resolved_web_search = web_search_provider or build_web_search_provider(
            resolved_settings, resolved_llm
        )
    resolved_qa = qa_service or QAService(
        store=resolved_store, retrieval_service=resolved_retrieval, settings=resolved_settings,
        llm_router=resolved_llm, web_search_provider=resolved_web_search,
    )
    resolved_ingestion = IngestionService(
        store=resolved_store,
        object_storage=resolved_storage,
        settings=resolved_settings,
        ocr_engine=resolved_ocr_engine,
        ocr_semaphore=resolved_ocr_semaphore,
        chunk_indexer=resolved_indexer,
    )

    should_run_watchdog = (
        enable_watchdog
        if enable_watchdog is not None
        else (resolved_settings.app_env != "test")
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        watchdog_task: asyncio.Task[None] | None = None
        if resolved_settings.offline_demo_mode and not getattr(app.state, "demo_seeded", False):
            async with app.state.demo_seed_lock:
                if not getattr(app.state, "demo_seeded", False):
                    await seed_offline_demo_corpus(
                        store=resolved_store,
                        object_storage=resolved_storage,
                        settings=resolved_settings,
                    )
                    app.state.demo_seeded = True

        await run_startup_reconciliation(
            resolved_store, resolved_storage, settings=resolved_settings
        )

        if should_run_watchdog:
            watchdog_task = asyncio.create_task(
                watchdog_loop(resolved_store, resolved_settings, resolved_storage)
            )
        try:
            yield
        finally:
            if watchdog_task is not None:
                watchdog_task.cancel()
                with suppress(asyncio.CancelledError):
                    await watchdog_task
            if engine is not None:
                await engine.dispose()

    app = FastAPI(
        title="AURA API",
        version=resolved_settings.app_version,
        docs_url="/api/docs" if resolved_settings.app_env != "production" else None,
        redoc_url=None,
        openapi_url=None if resolved_settings.app_env == "production" else "/openapi.json",
        lifespan=lifespan,
    )

    app.state.settings = resolved_settings
    app.state.db_engine = engine
    app.state.session_factory = session_factory
    app.state.rate_limiter = rate_limiter or InMemorySlidingWindowRateLimiter()
    app.state.auth_verifier = auth_verifier or NeonAuthVerifier(resolved_settings)
    app.state.object_storage = resolved_storage
    app.state.phase1_store = resolved_store
    app.state.ocr_engine = resolved_ocr_engine
    app.state.ocr_semaphore = resolved_ocr_semaphore
    app.state.ingestion_service = resolved_ingestion
    app.state.embedding_provider = resolved_provider
    app.state.retrieval_service = resolved_retrieval
    app.state.llm_router = resolved_llm
    app.state.web_search_provider = resolved_web_search
    app.state.qa_service = resolved_qa
    app.state.curriculum_audit_service = CurriculumAuditService(
        store=resolved_store, retrieval_service=resolved_retrieval, rrf_k=resolved_settings.rrf_k,
    )
    app.state.demo_seeded = False
    app.state.demo_seed_lock = asyncio.Lock()

    register_exception_handlers(app)

    # Starlette applies add_middleware LIFO: CORSMiddleware (outer) -> RequestIDMiddleware -> UnhandledExceptionMiddleware (inner)
    app.add_middleware(UnhandledExceptionMiddleware)
    app.add_middleware(RequestIDMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.frontend_origins_list,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Range",
            "If-None-Match",
            "X-Request-ID",
        ],
        expose_headers=resolved_settings.cors_expose_headers_list,
    )

    app.include_router(api_router)
    return app


app = create_app()
