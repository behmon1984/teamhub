from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from media_helpers import png_bytes, sql, stored_files, upload_voice, wav_bytes
from tenancy_helpers import World

from app.media import hooks


@pytest.fixture
def hook_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        hooks, "on_voice_updated", lambda v: calls.append((str(v.id), v.status.value))
    )
    return calls


async def test_upload_voice_creates_note_and_job(
    world: World, hook_calls: list[tuple[str, str]]
) -> None:
    r = await upload_voice(world.client, world.a2, wav_bytes(2.0), space_id=world.space_a)
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["status"] == "queued" and body["language"] == "en"
    assert body["transcript"] is None and body["error"] is None
    assert body["duration_seconds"] == pytest.approx(2.0, abs=0.05)
    assert "/v1/media/" in body["audio_url"]
    jobs = await sql(world.db_url, "SELECT status, attempt, voice_id FROM stt_jobs")
    assert [(str(j[0]), j[1], str(j[2])) for j in jobs] == [("queued", 0, body["id"])]
    assert hook_calls == [(body["id"], "queued")]
    # the original audio is playable from audio_url
    audio = await world.client.get(body["audio_url"])
    assert audio.status_code == 200 and audio.content == wav_bytes(2.0)
    assert audio.headers["content-disposition"].startswith("attachment")


async def test_voice_too_long_rejected_and_file_removed(world: World, media_dir: Path) -> None:
    r = await upload_voice(
        world.client, world.a2, wav_bytes(301, rate=4000), space_id=world.space_a
    )
    assert r.status_code == 400 and r.json()["code"] == "voice_too_long"
    assert stored_files(media_dir) == []
    assert await sql(world.db_url, "SELECT 1 FROM voice_notes") == []
    ok = await upload_voice(
        world.client, world.a2, wav_bytes(299, rate=4000), space_id=world.space_a
    )
    assert ok.status_code == 202


async def test_voice_accepts_audio_only(world: World, media_dir: Path) -> None:
    r = await upload_voice(world.client, world.a2, png_bytes(), space_id=world.space_a)
    assert r.status_code == 415
    # unknown duration (ogg we cannot parse) is accepted; the worker reports it later
    ogg = b"OggS\x00\x02" + b"\x00" * 40
    r = await upload_voice(world.client, world.a2, ogg, space_id=world.space_a)
    assert r.status_code == 202 and r.json()["duration_seconds"] is None


async def test_voice_upload_roles(world: World) -> None:
    assert (
        await upload_voice(world.client, world.a3, wav_bytes(), space_id=world.space_a)
    ).status_code == 403
    assert (
        await upload_voice(world.client, world.b1, wav_bytes(), space_id=world.space_a)
    ).status_code == 404
    assert (await upload_voice(world.client, {}, wav_bytes())).status_code == 401


async def _get(w: World, who: dict[str, str], vid: str) -> Any:
    return await w.client.get(f"/v1/voice/{vid}", headers=who)


async def test_get_voice_scoping(world: World) -> None:
    voice = (await upload_voice(world.client, world.a2, wav_bytes(), space_id=world.space_a)).json()
    for who in (world.a2, world.a1, world.a3, world.admin):  # author, members, viewer, superadmin
        r = await _get(world, who, voice["id"])
        assert r.status_code == 200 and r.json()["id"] == voice["id"]
    other = await _get(world, world.b1, voice["id"])  # cross-space IDOR
    unknown = await _get(world, world.b1, str(uuid.uuid4()))
    assert other.status_code == 404
    assert {k: v for k, v in other.json().items() if k != "request_id"} == {
        k: v for k, v in unknown.json().items() if k != "request_id"
    }
    assert (await world.client.get(f"/v1/voice/{voice['id']}")).status_code == 401


async def test_private_voice_is_author_only(world: World) -> None:
    voice = (await upload_voice(world.client, world.a2, wav_bytes())).json()
    assert (await _get(world, world.a2, voice["id"])).status_code == 200
    for who in (world.a1, world.a3, world.b1):
        assert (await _get(world, who, voice["id"])).status_code == 404


async def test_transcript_is_never_auto_inserted(world: World) -> None:
    voice = (await upload_voice(world.client, world.a2, wav_bytes(), space_id=world.space_a)).json()
    rows = await sql(world.db_url, "SELECT count(*) FROM attachments WHERE linked_at IS NULL")
    assert rows[0][0] == 0  # voice audio is owned by its note, never GC'd as unlinked
    assert voice["transcript"] is None
