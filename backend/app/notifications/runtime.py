"""Process-wide wiring for background delivery (set by ``triggers.install(app)``).

Fan-out never blocks a request: work is spawned as an asyncio task. ``drain()`` waits for all
pending tasks (tests, graceful shutdown).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.messaging.broker import Broker

log = logging.getLogger(__name__)


@dataclass
class Runtime:
    app: FastAPI
    # Test seam: transport for the Resend client (no network in tests).
    http_transport: httpx.AsyncBaseTransport | None = None

    @property
    def settings(self) -> Settings:
        settings: Settings = self.app.state.settings
        return settings

    @property
    def broker(self) -> Broker:
        broker: Broker = self.app.state.broker
        return broker

    @property
    def sessionmaker(self) -> async_sessionmaker[AsyncSession] | None:
        sm: async_sessionmaker[AsyncSession] | None = getattr(self.app.state, "sessionmaker", None)
        return sm


_runtime: Runtime | None = None
_tasks: set[asyncio.Task[Any]] = set()


def set_runtime(runtime: Runtime | None) -> None:
    global _runtime
    _runtime = runtime


def get_runtime() -> Runtime | None:
    return _runtime


def spawn(coro: Coroutine[Any, Any, None]) -> None:
    """Run ``coro`` in the background; errors are logged (type only), never raised."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        coro.close()
        log.warning("notification task dropped: no running event loop")
        return
    task = loop.create_task(_guard(coro))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _guard(coro: Coroutine[Any, Any, None]) -> None:
    try:
        await coro
    except Exception as exc:
        log.error("notification task failed", extra={"error": type(exc).__name__})


async def drain() -> None:
    """Wait until no notification task is pending (including tasks they spawn)."""
    while _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)
