from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.middleware.cors import CORSMiddleware

from app.api import health, webhooks, ws
from app.api.errors import install_error_handlers
from app.api.v1 import router as v1_router
from app.api.ws import WsTiming
from app.auth.email_otp import build_email_sender
from app.auth.otp import build_otp_provider
from app.config import Settings, get_settings
from app.db import make_engine, make_sessionmaker
from app.logging_setup import RequestIdMiddleware, configure_logging
from app.mcp import server as mcp_server
from app.media.limits import BodyLimitMiddleware
from app.media.stt import expire_overdue
from app.messaging import voice_events
from app.messaging.broker import InMemoryBroker
from app.notifications import triggers as notification_triggers
from app.plane_sync.reconcile import reconcile_loop
from app.plane_sync.service import PlaneEnv


async def _sweep_loop(sessions: async_sessionmaker[AsyncSession], interval: float) -> None:
    """Fail voice notes past their STT deadline; one bad pass never stops the loop."""
    log = logging.getLogger("teamhub.stt_sweeper")
    while True:
        await asyncio.sleep(interval)
        try:
            async with sessions() as db:
                failed = await expire_overdue(db)
            if failed:
                log.info("voice notes timed out", extra={"count": len(failed)})
        except Exception as exc:
            log.error("sweeper pass failed", extra={"error": type(exc).__name__})


async def _run_mcp(manager: Any, ready: asyncio.Event, stop: asyncio.Event) -> None:
    """Own task for the MCP session manager (its task group must enter and exit in one task)."""
    try:
        async with manager.run():
            ready.set()
            await stop.wait()
    finally:
        ready.set()  # never leave startup hanging if the manager failed to start


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_json)
    log = logging.getLogger("teamhub")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(settings)
        app.state.engine = engine
        app.state.sessionmaker = make_sessionmaker(engine) if engine else None
        log.info("startup", extra={"env": settings.env})
        reconciler: asyncio.Task[None] | None = None
        if app.state.sessionmaker is not None and settings.plane_reconcile_interval_seconds > 0:
            reconciler = asyncio.create_task(
                reconcile_loop(
                    app.state.sessionmaker,
                    app.state.plane_env,
                    settings.plane_reconcile_interval_seconds,
                )
            )
        sweeper: asyncio.Task[None] | None = None
        sessions = app.state.sessionmaker
        if sessions is not None and settings.stt_sweep_interval_seconds > 0:
            sweeper = asyncio.create_task(
                _sweep_loop(sessions, settings.stt_sweep_interval_seconds)
            )
        mcp_stop = asyncio.Event()
        mcp_ready = asyncio.Event()
        mcp_task = asyncio.create_task(_run_mcp(app.state.mcp_manager, mcp_ready, mcp_stop))
        try:
            await mcp_ready.wait()
            yield
        finally:
            mcp_stop.set()
            await asyncio.gather(mcp_task, return_exceptions=True)
            if reconciler is not None:
                reconciler.cancel()
                await asyncio.gather(reconciler, return_exceptions=True)
            if sweeper is not None:
                sweeper.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sweeper
            if engine is not None:
                await engine.dispose()

    docs = not settings.is_production
    app = FastAPI(
        title="TeamHub API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.settings = settings
    # Raises at startup if the fake provider is selected in production.
    app.state.otp_provider = build_otp_provider(settings)
    # Raises at startup in production if email sign-in is enabled but mail cannot be sent.
    app.state.email_sender = build_email_sender(settings)
    app.state.sessionmaker = None
    app.state.plane_env = PlaneEnv(settings)
    app.state.broker = InMemoryBroker()  # single API instance; swap for LISTEN/NOTIFY later
    app.state.ws_timing = WsTiming()
    voice_events.install(app)
    notification_triggers.install(app)
    install_error_handlers(app)
    app.add_middleware(
        BodyLimitMiddleware,
        default_limit=settings.max_body_bytes,
        max_file_bytes=settings.media_max_bytes,
    )
    app.add_middleware(RequestIdMiddleware)
    if settings.cors_allow_origins:
        # Added last = outermost: a preflight never reaches the upload limit, request-id or auth.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_allow_origins,
            allow_credentials=False,  # bearer tokens, no cookies
            allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "Accept",
                "Accept-Language",
                "X-Request-Id",
            ],
            expose_headers=["Retry-After", "X-Request-Id"],
            max_age=600,
        )
    app.include_router(health.router)
    app.include_router(ws.router)
    app.include_router(v1_router)
    app.include_router(webhooks.router)
    mcp_server.install(app)
    return app


def _build() -> FastAPI:
    return create_app()


app = _build()
