"""Client-side pacing for Plane's per-API-key rate limit (default 60 requests/minute)."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from uuid import UUID

import httpx

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]


class RateGate:
    """Sliding-window limiter: at most ``limit`` acquisitions per ``window`` seconds."""

    def __init__(
        self,
        limit: int,
        window: float = 60.0,
        *,
        clock: Clock = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._limit = limit
        self._window = window
        self._clock = clock
        self._sleep = sleep
        self._stamps: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = self._clock()
                while self._stamps and now - self._stamps[0] >= self._window:
                    self._stamps.popleft()
                if len(self._stamps) < self._limit:
                    self._stamps.append(now)
                    return
                await self._sleep(self._stamps[0] + self._window - now)


class PacedTransport(httpx.AsyncBaseTransport):
    """Wrap a transport so every request first passes the gate."""

    def __init__(self, inner: httpx.AsyncBaseTransport, gate: RateGate) -> None:
        self._inner = inner
        self._gate = gate

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await self._gate.acquire()
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


_gates: dict[UUID, RateGate] = {}


def gate_for(space_id: UUID, per_minute: int) -> RateGate:
    """One gate per space (= per Plane API key), shared by webhook processing and reconcile."""
    gate = _gates.get(space_id)
    if gate is None:
        gate = _gates[space_id] = RateGate(per_minute)
    return gate
