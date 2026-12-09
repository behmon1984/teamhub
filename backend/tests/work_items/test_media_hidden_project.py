"""Media linked to a hidden project is only visible to that project's members (and superadmin)."""

from __future__ import annotations

from typing import Any

from wi_helpers import WiWorld


async def _attachment(ww: WiWorld, who: dict[str, str], aid: str) -> int:
    r = await ww.call("GET", f"/v1/attachments/{aid}", who, params={"redirect": "false"})
    return r.status_code


async def _voice(ww: WiWorld, who: dict[str, str], vid: str) -> int:
    return (await ww.call("GET", f"/v1/voice/{vid}", who)).status_code


async def _voice_audio_attachment(ww: WiWorld, vid: str) -> str:
    rows = await ww.sql("SELECT attachment_id FROM voice_notes WHERE id = :i", i=vid)
    return str(rows[0][0])


async def _check_visibility(ww: WiWorld, attachment: str, voice: str) -> None:
    audio = await _voice_audio_attachment(ww, voice)
    w = ww.w
    # a1 is a member of the hidden project; a2 is only a member of the space.
    for who, expected in ((w.a1, 200), (w.admin, 200), (w.a2, 404), (w.a3, 404), (w.b1, 404)):
        assert await _attachment(ww, who, attachment) == expected, who
        assert await _attachment(ww, who, audio) == expected, who
        assert await _voice(ww, who, voice) == expected, who


async def test_message_media_in_hidden_project(ww: WiWorld) -> None:
    w = ww.w
    a = await ww.upload(w.a1, space_id=w.space_a)
    v = await ww.voice(w.a1, space_id=w.space_a)
    # Before it is linked the space rule applies (a2 sees an unlinked space upload).
    assert await _attachment(ww, w.a2, a["id"]) == 200
    r = await ww.call(
        "POST",
        f"/v1/channels/{ww.channels[w.proj_a_hidden]}/messages",
        w.a1,
        json={"body": "secret", "attachment_ids": [a["id"]], "voice_id": v["id"]},
    )
    assert r.status_code == 201, r.text
    await _check_visibility(ww, a["id"], v["id"])


async def test_message_media_in_open_project_stays_visible_to_the_space(ww: WiWorld) -> None:
    w = ww.w
    a = await ww.upload(w.a1, space_id=w.space_a)
    v = await ww.voice(w.a1, space_id=w.space_a)
    r = await ww.call(
        "POST",
        f"/v1/channels/{ww.ch_a}/messages",
        w.a1,
        json={"body": "open", "attachment_ids": [a["id"]], "voice_id": v["id"]},
    )
    assert r.status_code == 201, r.text
    for who in (w.a1, w.a2, w.a3, w.admin):
        assert await _attachment(ww, who, a["id"]) == 200
        assert await _voice(ww, who, v["id"]) == 200
    assert await _attachment(ww, w.b1, a["id"]) == 404


async def test_general_channel_media_stays_visible_to_the_space(ww: WiWorld) -> None:
    w = ww.w
    a = await ww.upload(w.a1, space_id=w.space_a)
    r = await ww.call(
        "POST",
        f"/v1/channels/{ww.channels['general-' + w.space_a]}/messages",
        w.a1,
        json={"body": "hello", "attachment_ids": [a["id"]]},
    )
    assert r.status_code == 201, r.text
    assert await _attachment(ww, w.a2, a["id"]) == 200


async def test_work_item_and_comment_media_in_hidden_project(ww: WiWorld) -> None:
    w = ww.w
    a = await ww.upload(w.a1, space_id=w.space_a)
    v = await ww.voice(w.a1, space_id=w.space_a)
    item = await ww.bug_ok(
        w.a1, project=w.proj_a_hidden, attachment_ids=[a["id"]], voice_id=v["id"]
    )
    await _check_visibility(ww, a["id"], v["id"])

    ca = await ww.upload(w.a1, space_id=w.space_a)
    cv = await ww.voice(w.a1, space_id=w.space_a)
    body: dict[str, Any] = {"body": "note", "attachment_ids": [ca["id"]], "voice_id": cv["id"]}
    r = await ww.call("POST", f"/v1/work-items/{item['id']}/comments", w.a1, json=body)
    assert r.status_code == 201, r.text
    await _check_visibility(ww, ca["id"], cv["id"])
