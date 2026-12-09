"""T7 seam: message attachments / voice are linked through app.media.linking."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import FastAPI
from tenancy_helpers import A2
from wi_helpers import WiWorld
from ws_client import WsClient

from app.media import hooks
from app.models import VoiceNote


async def _post(ww: WiWorld, who: dict[str, str], **extra: Any) -> Any:
    return await ww.call(
        "POST", f"/v1/channels/{ww.ch_a}/messages", who, json={"body": "see", **extra}
    )


async def test_message_with_attachments_and_voice_round_trip(ww: WiWorld) -> None:
    a = await ww.upload(ww.w.a2, space_id=ww.w.space_a)
    v = await ww.voice(ww.w.a2, space_id=ww.w.space_a)
    r = await _post(ww, ww.w.a2, attachment_ids=[a["id"]], voice_id=v["id"])
    assert r.status_code == 201, r.text
    body = r.json()
    assert [x["id"] for x in body["attachments"]] == [a["id"]]
    assert body["voice"]["id"] == v["id"] and body["voice"]["audio_url"].startswith("http")
    listed = (await ww.call("GET", f"/v1/channels/{ww.ch_a}/messages", ww.w.a1)).json()["items"]
    assert listed[0]["attachments"][0]["filename"] == a["filename"]
    assert listed[0]["voice"]["id"] == v["id"]


async def test_private_upload_is_bound_to_the_space(ww: WiWorld) -> None:
    a = await ww.upload(ww.w.a2)  # no space: private
    r = await _post(ww, ww.w.a2, attachment_ids=[a["id"]])
    assert r.status_code == 201, r.text
    rows = await ww.sql(
        "SELECT space_id::text, linked_at IS NOT NULL FROM attachments WHERE id = :i", i=a["id"]
    )
    assert rows[0][0] == ww.w.space_a and rows[0][1] is True


async def test_bad_media_gets_the_same_422(ww: WiWorld) -> None:
    foreign_space = await ww.upload(ww.w.b1, space_id=ww.w.space_b)
    others = await ww.upload(ww.w.a1, space_id=ww.w.space_a)
    mine = await ww.upload(ww.w.a2, space_id=ww.w.space_a)
    assert (await _post(ww, ww.w.a2, attachment_ids=[mine["id"]])).status_code == 201
    bodies = []
    for bad in (foreign_space["id"], others["id"], mine["id"], str(uuid.uuid4())):
        r = await _post(ww, ww.w.a2, attachment_ids=[bad])
        assert r.status_code == 422 and r.json()["code"] == "validation_error", bad
        body = r.json()
        body.pop("request_id")
        bodies.append(body)
    assert all(b == bodies[0] for b in bodies)
    # a voice note of someone else
    other_voice = await ww.voice(ww.w.a1, space_id=ww.w.space_a)
    r = await _post(ww, ww.w.a2, voice_id=other_voice["id"])
    assert r.status_code == 422


async def test_voice_updated_reaches_the_author_socket(ww: WiWorld) -> None:
    app: FastAPI = ww.client.app  # type: ignore[attr-defined]
    token = ww.w.a2["Authorization"].removeprefix("Bearer ")
    v = await ww.voice(ww.w.a2, space_id=ww.w.space_a)
    async with WsClient(app) as ws:
        await ws.send({"type": "auth", "token": token})
        await ws.recv_type("auth.ok")
        async with ww.pw.sessionmaker() as db:
            voice = await db.get(VoiceNote, uuid.UUID(v["id"]))
            assert voice is not None
            hooks.on_voice_updated(voice)
        event = await ws.recv_type("voice.updated")
        assert event["data"]["id"] == v["id"]
    # someone else does not get it
    token_a1 = ww.w.a1["Authorization"].removeprefix("Bearer ")
    async with WsClient(app) as ws1:
        await ws1.send({"type": "auth", "token": token_a1})
        await ws1.recv_type("auth.ok")
        async with ww.pw.sessionmaker() as db:
            voice = await db.get(VoiceNote, uuid.UUID(v["id"]))
            assert voice is not None
            hooks.on_voice_updated(voice)
        await ws1.expect_silence()
    assert A2
