from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from msg_helpers import MsgWorld
from tenancy_helpers import A1, A2, B1
from ws_client import WsClient

from app.api.ws import WsTiming
from app.auth.tokens import ACCESS_TTL, create_access_token, decode_access_token
from app.messaging.broker import make_event


def _token(headers: dict[str, str]) -> str:
    return headers["Authorization"].removeprefix("Bearer ")


async def _connect(app: FastAPI, headers: dict[str, str]) -> WsClient:
    ws = await WsClient(app).__aenter__()
    await ws.send({"type": "auth", "token": _token(headers)})
    assert (await ws.recv_type("auth.ok"))["type"] == "auth.ok"
    return ws


@pytest.fixture
def app(mw: MsgWorld) -> FastAPI:
    a: FastAPI = mw.w.client.app  # type: ignore[attr-defined]
    a.state.ws_timing = WsTiming(auth_timeout=0.3, ping_interval=25, pong_timeout=60)
    return a


# ---- handshake ------------------------------------------------------------------------


async def test_auth_timeout_closes_4401(app: FastAPI) -> None:
    async with WsClient(app) as ws:
        await ws.expect_close(4401)


async def test_bad_token_and_bad_first_message_close_4401(app: FastAPI) -> None:
    for first in (
        {"type": "auth", "token": "not-a-jwt"},
        {"type": "auth"},
        {"type": "subscribe", "channel_ids": []},
    ):
        async with WsClient(app) as ws:
            await ws.send(first)
            await ws.expect_close(4401)


async def test_token_in_query_string_is_ignored(mw: MsgWorld, app: FastAPI) -> None:
    qs = f"token={_token(mw.w.a1)}".encode()
    async with WsClient(app, query_string=qs) as ws:
        await ws.expect_close(4401)  # no first-message auth -> timeout


async def test_revoked_session_token_rejected(mw: MsgWorld, app: FastAPI) -> None:
    claims = decode_access_token(app.state.settings, _token(mw.w.a2))
    r = await mw.w.call("GET", "/v1/me/sessions", mw.w.a2)
    assert r.status_code == 200
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(mw.w.db_url)
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE auth_sessions SET revoked_at = now() WHERE id = :i"),
            {"i": claims.session_id},
        )
    await engine.dispose()
    async with WsClient(app) as ws:
        await ws.send({"type": "auth", "token": _token(mw.w.a2)})
        await ws.expect_close(4401)


async def test_token_expiry_closes_4401(mw: MsgWorld, app: FastAPI) -> None:
    claims = decode_access_token(app.state.settings, _token(mw.w.a1))
    short = create_access_token(
        app.state.settings,
        claims.user_id,
        claims.session_id,
        now=datetime.now(UTC) - ACCESS_TTL + timedelta(seconds=1),
    )
    async with WsClient(app) as ws:
        await ws.send({"type": "auth", "token": short})
        assert (await ws.recv_type("auth.ok"))["type"] == "auth.ok"
        await ws.expect_close(4401, timeout=4)


async def test_ping_and_pong_deadline(mw: MsgWorld, app: FastAPI) -> None:
    app.state.ws_timing = WsTiming(auth_timeout=2, ping_interval=0.1, pong_timeout=0.35)
    ws = await _connect(app, mw.w.a1)
    try:
        assert (await ws.recv_type("ping"))["type"] == "ping"
        await ws.send({"type": "pong"})
        await ws.expect_close(1001, timeout=3)  # no further pongs
    finally:
        await ws.__aexit__()


# ---- delivery and isolation -----------------------------------------------------------


async def test_message_events_reach_members_only(mw: MsgWorld, app: FastAPI) -> None:
    w = mw.w
    ws_a2, ws_b1 = await _connect(app, w.a2), await _connect(app, w.b1)
    try:
        msg = await mw.post_ok(w.a1, mw.gen_a, "hello")
        ev = await ws_a2.recv_type("message.created")
        assert ev["data"]["id"] == msg["id"] and ev["data"]["body"] == "hello"
        assert ev["id"] and ev["ts"]
        await w.call("PATCH", f"/v1/messages/{msg['id']}", w.a1, json={"body": "hello 2"})
        assert (await ws_a2.recv_type("message.updated"))["data"]["body"] == "hello 2"
        await w.call("DELETE", f"/v1/messages/{msg['id']}", w.a1)
        deleted = await ws_a2.recv_type("message.deleted")
        assert deleted["data"]["deleted"] is True and deleted["data"]["body"] == ""
        # space B user got nothing from space A
        await ws_b1.expect_silence()
        # and B's traffic never reaches A
        await mw.post_ok(w.b1, mw.gen_b, "b only")
        await ws_a2.expect_silence()
    finally:
        await ws_a2.__aexit__()
        await ws_b1.__aexit__()


async def test_hidden_project_events_only_to_project_members(mw: MsgWorld, app: FastAPI) -> None:
    w = mw.w
    ws_a1, ws_a2 = await _connect(app, w.a1), await _connect(app, w.a2)
    try:
        await mw.post_ok(w.a1, mw.hidden_ch, "secret")
        assert (await ws_a1.recv_type("message.created"))["data"]["body"] == "secret"
        await ws_a2.expect_silence()
    finally:
        await ws_a1.__aexit__()
        await ws_a2.__aexit__()


async def test_removed_member_stops_receiving(mw: MsgWorld, app: FastAPI) -> None:
    w = mw.w
    ws_a2 = await _connect(app, w.a2)
    try:
        await mw.post_ok(w.a1, mw.gen_a, "before")
        await ws_a2.recv_type("message.created")
        r = await w.call(
            "DELETE", f"/v1/admin/spaces/{w.space_a}/members/{w.user_ids[A2]}", w.admin
        )
        assert r.status_code == 204, r.text
        await mw.post_ok(w.a1, mw.gen_a, "after removal")
        await ws_a2.expect_silence()
    finally:
        await ws_a2.__aexit__()


async def test_subscribe_filters_and_ignores_foreign_channels(mw: MsgWorld, app: FastAPI) -> None:
    w = mw.w
    ws_b1 = await _connect(app, w.b1)
    ws_a2 = await _connect(app, w.a2)
    try:
        # B subscribes to A's channel and a random id: silently ignored, nothing delivered.
        await ws_b1.send(
            {"type": "subscribe", "channel_ids": [mw.gen_a, str(uuid.uuid4()), "junk"]}
        )
        await mw.post_ok(w.a1, mw.gen_a, "x")
        await ws_b1.expect_silence()
        await ws_a2.recv_type("message.created")  # a2 is unfiltered so far
        # A2 narrows to the project channel only.
        await ws_a2.send({"type": "subscribe", "channel_ids": [mw.proj_a_ch, mw.hidden_ch]})
        await ws_a2.expect_silence(t=0.3)
        await mw.post_ok(w.a1, mw.gen_a, "general: filtered out")
        await ws_a2.expect_silence()
        await mw.post_ok(w.a1, mw.hidden_ch, "hidden: not allowed for a2")
        await ws_a2.expect_silence()
        await mw.post_ok(w.a1, mw.proj_a_ch, "project")
        assert (await ws_a2.recv_type("message.created"))["data"]["body"] == "project"
    finally:
        await ws_b1.__aexit__()
        await ws_a2.__aexit__()


async def test_read_updated_goes_to_reader_only(mw: MsgWorld, app: FastAPI) -> None:
    w = mw.w
    msg = await mw.post_ok(w.a1, mw.gen_a, "read me")
    ws_a2, ws_a1 = await _connect(app, w.a2), await _connect(app, w.a1)
    try:
        await w.call(
            "POST", f"/v1/channels/{mw.gen_a}/read", w.a2, json={"last_read_message_id": msg["id"]}
        )
        ev = await ws_a2.recv_type("read.updated")
        assert ev["data"]["channel_id"] == mw.gen_a and ev["data"]["unread_count"] == 0
        await ws_a1.expect_silence()
    finally:
        await ws_a2.__aexit__()
        await ws_a1.__aexit__()


async def test_voice_updated_delivered_to_author_only(mw: MsgWorld, app: FastAPI) -> None:
    """T9's hook will call ``broker.publish_to_user``; prove the seam delivers to one user."""
    w = mw.w
    ws_a1, ws_a2 = await _connect(app, w.a1), await _connect(app, w.a2)
    try:
        event = make_event("voice.updated", {"id": str(uuid.uuid4()), "status": "done"})
        await app.state.broker.publish_to_user(uuid.UUID(w.user_ids[A1]), event)
        got = await ws_a1.recv_type("voice.updated")
        assert got["data"]["status"] == "done"
        await ws_a2.expect_silence()
    finally:
        await ws_a1.__aexit__()
        await ws_a2.__aexit__()


async def test_presence_goes_to_space_peers_only(mw: MsgWorld, app: FastAPI) -> None:
    w = mw.w
    ws_a2, ws_b1 = await _connect(app, w.a2), await _connect(app, w.b1)
    try:
        ws_a1 = await _connect(app, w.a1)
        ev = await ws_a2.recv_type("presence")
        assert ev["data"]["user_id"] == w.user_ids[A1] and ev["data"]["state"] == "online"
        await ws_a1.send({"type": "presence", "state": "away"})
        assert (await ws_a2.recv_type("presence"))["data"]["state"] == "away"
        await ws_a1.__aexit__()
        await ws_b1.expect_silence(ignore=("ping",), t=0.3)  # B shares no space with A
    finally:
        await ws_a2.__aexit__()
        await ws_b1.__aexit__()
    assert B1 and w.user_ids[B1]
