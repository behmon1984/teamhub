"""``/ws`` realtime endpoint (contract: ``x-websocket`` in docs/openapi.yaml).

The token travels only in the FIRST message ({"type":"auth","token":...}); anything in the
URL is never read. Auth failure, timeout and token expiry close with code 4401.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.errors import ApiError
from app.auth.deps import AuthContext, load_auth_context
from app.auth.tokens import AccessClaims, TokenError, decode_access_token
from app.config import Settings
from app.messaging.access import channel_access_for
from app.messaging.broker import Broker, Connection, make_event
from app.models import SpaceMember, User

log = logging.getLogger(__name__)
router = APIRouter()

CLOSE_UNAUTHENTICATED = 4401
CLOSE_OVERLOADED = 1013
MAX_SUBSCRIPTIONS = 200


@dataclass
class WsTiming:
    auth_timeout: float = 10.0
    ping_interval: float = 25.0
    pong_timeout: float = 60.0


async def _read_json(ws: WebSocket) -> dict[str, Any] | None:
    try:
        data = await ws.receive_json()
    except (ValueError, KeyError):
        return None
    return data if isinstance(data, dict) else None


async def _authenticate(
    ws: WebSocket, settings: Settings, sessionmaker: async_sessionmaker[Any], deadline: float
) -> tuple[AuthContext, AccessClaims] | None:
    try:
        async with asyncio.timeout(deadline):
            first = await _read_json(ws)
    except (TimeoutError, WebSocketDisconnect):
        return None
    if first is None or first.get("type") != "auth" or not isinstance(first.get("token"), str):
        return None
    try:
        claims = decode_access_token(settings, first["token"])
    except TokenError:
        return None
    async with sessionmaker() as db:
        ctx = await load_auth_context(db, claims)
        if ctx is not None:
            db.expunge_all()
    return None if ctx is None else (ctx, claims)


async def _co_member_ids(
    sessionmaker: async_sessionmaker[Any], user_id: uuid.UUID
) -> set[uuid.UUID]:
    async with sessionmaker() as db:
        mine = select(SpaceMember.space_id).where(SpaceMember.user_id == user_id)
        rows = await db.scalars(
            select(SpaceMember.user_id).where(SpaceMember.space_id.in_(mine)).distinct()
        )
        return set(rows)


async def _publish_presence(
    broker: Broker, sessionmaker: async_sessionmaker[Any], user_id: uuid.UUID, state: str
) -> None:
    try:
        peers = await _co_member_ids(sessionmaker, user_id)
        peers.discard(user_id)
        data = {
            "user_id": str(user_id),
            "state": state,
            "last_seen_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        await broker.publish_to_users(peers, make_event("presence", data))
    except Exception:
        log.exception("presence publish failed")


async def _handle_client_message(
    msg: dict[str, Any],
    conn: Connection,
    user: User,
    broker: Broker,
    sessionmaker: async_sessionmaker[Any],
) -> bool:
    """Returns True when the message was a pong."""
    kind = msg.get("type")
    if kind == "pong":
        return True
    if kind == "subscribe":
        raw = msg.get("channel_ids")
        wanted: set[uuid.UUID] = set()
        if isinstance(raw, list):
            for item in raw[:MAX_SUBSCRIPTIONS]:
                with contextlib.suppress(ValueError, TypeError, AttributeError):
                    wanted.add(uuid.UUID(str(item)))
        allowed: set[uuid.UUID] = set()
        async with sessionmaker() as db:
            for cid in wanted:
                try:
                    await channel_access_for(db, user, cid)
                except ApiError:
                    continue  # silently ignored per contract
                allowed.add(cid)
        conn.channel_filter = allowed
    elif kind == "presence":
        state = msg.get("state")
        if state in ("online", "away"):
            await _publish_presence(broker, sessionmaker, user.id, state)
    # "typing": accepted, but the contract defines no server-to-client typing event.
    return False


@router.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    app = ws.app
    settings: Settings = app.state.settings
    broker: Broker = app.state.broker
    timing: WsTiming = app.state.ws_timing
    sessionmaker: async_sessionmaker[Any] | None = app.state.sessionmaker

    await ws.accept()
    if sessionmaker is None:
        await ws.close(code=CLOSE_UNAUTHENTICATED)
        return
    auth = await _authenticate(ws, settings, sessionmaker, timing.auth_timeout)
    if auth is None:
        await ws.close(code=CLOSE_UNAUTHENTICATED)
        return
    ctx, claims = auth
    user = ctx.user

    conn = Connection(user.id)
    first_connection = not broker.is_online(user.id)
    broker.register(conn)
    await ws.send_json({"type": "auth.ok"})
    if first_connection:
        await _publish_presence(broker, sessionmaker, user.id, "online")
    last_pong = time.monotonic()
    close_code = 1000

    async def reader() -> None:
        nonlocal last_pong
        while True:
            msg = await _read_json(ws)
            if msg is None:
                continue
            if await _handle_client_message(msg, conn, user, broker, sessionmaker):
                last_pong = time.monotonic()

    async def writer() -> None:
        while True:
            event = await conn.queue.get()
            await ws.send_json(event)

    async def heartbeat() -> int:
        """Ping, enforce pong deadline, token expiry and session validity. Returns close code."""
        while True:
            remaining = (claims.expires_at - datetime.now(UTC)).total_seconds()
            if remaining <= 0:
                return CLOSE_UNAUTHENTICATED
            await asyncio.sleep(min(timing.ping_interval, remaining))
            if (claims.expires_at - datetime.now(UTC)).total_seconds() <= 0:
                return CLOSE_UNAUTHENTICATED
            if conn.overflowed:
                return CLOSE_OVERLOADED
            if time.monotonic() - last_pong > timing.pong_timeout:
                return 1001
            async with sessionmaker() as db:
                if await load_auth_context(db, claims) is None:
                    return CLOSE_UNAUTHENTICATED
            await ws.send_json({"type": "ping"})

    tasks = {
        asyncio.create_task(reader()),
        asyncio.create_task(writer()),
        asyncio.create_task(heartbeat()),
    }
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            if t.cancelled():
                continue
            exc = t.exception()
            if exc is None:
                close_code = t.result() or 1000
            elif not isinstance(exc, WebSocketDisconnect | RuntimeError):
                log.error("websocket error", extra={"error_type": type(exc).__name__})
                close_code = 1011
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        broker.unregister(conn)
        if not broker.is_online(user.id):
            await _publish_presence(broker, sessionmaker, user.id, "away")
        with contextlib.suppress(Exception):
            await ws.close(code=close_code)
