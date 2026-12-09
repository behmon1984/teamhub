"""Minimal in-loop ASGI websocket client (Starlette's TestClient runs its own loop, which
cannot share asyncpg connections with the async fixtures)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import FastAPI


class Closed(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


class WsClient:
    def __init__(self, app: FastAPI, query_string: bytes = b"") -> None:
        self.app = app
        self.query_string = query_string
        self._to_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._from_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> WsClient:
        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "path": "/ws",
            "raw_path": b"/ws",
            "root_path": "",
            "query_string": self.query_string,
            "headers": [],
            "client": ("203.0.113.9", 5000),
            "server": ("test", 80),
            "subprotocols": [],
            "state": {},
        }
        self._task = asyncio.create_task(self.app(scope, self._to_app.get, self._from_app.put))  # type: ignore[arg-type]
        await self._to_app.put({"type": "websocket.connect"})
        accepted = await asyncio.wait_for(self._from_app.get(), 5)
        assert accepted["type"] == "websocket.accept", accepted
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._to_app.put({"type": "websocket.disconnect", "code": 1000})
        assert self._task is not None
        try:
            await asyncio.wait_for(self._task, 5)
        except (TimeoutError, Exception):
            self._task.cancel()

    async def send(self, obj: dict[str, Any]) -> None:
        await self._to_app.put({"type": "websocket.receive", "text": json.dumps(obj)})

    async def recv(self, timeout: float = 3.0) -> dict[str, Any]:  # noqa: ASYNC109
        """Next JSON frame; raises Closed(code) if the server closed instead."""
        msg = await asyncio.wait_for(self._from_app.get(), timeout)
        if msg["type"] == "websocket.close":
            raise Closed(msg.get("code", 1000))
        assert msg["type"] == "websocket.send", msg
        data: dict[str, Any] = json.loads(msg["text"])
        return data

    async def recv_type(self, type_: str, timeout: float = 3.0) -> dict[str, Any]:  # noqa: ASYNC109
        """Skip unrelated frames (presence, ping) until one of ``type_`` arrives."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            event = await self.recv(max(0.01, deadline - loop.time()))
            if event["type"] == type_:
                return event

    async def expect_silence(
        self, ignore: tuple[str, ...] = ("presence", "ping"), t: float = 0.4
    ) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + t
        while loop.time() < deadline:
            try:
                event = await self.recv(max(0.01, deadline - loop.time()))
            except TimeoutError:
                return
            assert event["type"] in ignore, f"unexpected event: {event}"

    async def expect_close(self, code: int, timeout: float = 3.0) -> None:  # noqa: ASYNC109
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            try:
                await self.recv(max(0.01, deadline - loop.time()))
            except Closed as c:
                assert c.code == code, c.code
                return
