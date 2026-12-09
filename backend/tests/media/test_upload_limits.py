"""Per-user upload rate limit, storage quota, space requirement and orphan-voice GC."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from media_helpers import png_bytes, sql, stored_files, upload, upload_voice, wav_bytes
from tenancy_helpers import World, insert_user, login

from app.cli import main as cli_main
from app.config import Settings
from app.media.gc import collect_orphan_voice

LONELY = "09129990000"


@pytest.fixture
def make_settings(make_settings: Callable[..., Settings]) -> Callable[..., Settings]:
    def _make(**overrides: object) -> Settings:
        values: dict[str, object] = {"upload_rate_per_hour": 3, "voice_rate_per_hour": 2}
        values.update(overrides)
        return make_settings(**values)

    return _make


async def test_upload_rate_limit_is_per_user(world: World) -> None:
    for _ in range(3):
        r = await upload(world.client, world.a2, png_bytes(), space_id=world.space_a)
        assert r.status_code == 201, r.text
    r = await upload(world.client, world.a2, png_bytes(), space_id=world.space_a)
    assert r.status_code == 429
    assert r.json()["code"] == "rate_limited"
    # Another user has their own budget, and voice has its own bucket.
    assert (
        await upload(world.client, world.a1, png_bytes(), space_id=world.space_a)
    ).status_code == 201
    assert (
        await upload_voice(world.client, world.a2, wav_bytes(), space_id=world.space_a)
    ).status_code == 202


async def test_voice_rate_limit(world: World, media_dir: Path) -> None:
    for _ in range(2):
        r = await upload_voice(world.client, world.a2, wav_bytes(), space_id=world.space_a)
        assert r.status_code == 202, r.text
    r = await upload_voice(world.client, world.a2, wav_bytes(), space_id=world.space_a)
    assert r.status_code == 429
    assert r.json()["code"] == "rate_limited"
    assert len(stored_files(media_dir)) == 2  # the rejected one never touched the disk


async def test_rejected_space_check_does_not_use_budget(world: World) -> None:
    for _ in range(5):  # viewer into a space: 403 each time, never counted
        r = await upload(world.client, world.a3, png_bytes(), space_id=world.space_a)
        assert r.status_code == 403
    assert (await upload(world.client, world.a3, png_bytes(), space_id=None)).status_code == 201


class TestQuota:
    @pytest.fixture
    def make_settings(  # type: ignore[override]
        self, make_settings: Callable[..., Settings]
    ) -> Callable[..., Settings]:
        def _make(**overrides: object) -> Settings:
            return make_settings(media_quota_bytes=2 * len(png_bytes()) + 10, **overrides)

        return _make

    async def test_quota_counts_attachments_and_voice(self, world: World, media_dir: Path) -> None:
        assert (await upload(world.client, world.a2, png_bytes())).status_code == 201
        assert (await upload(world.client, world.a2, png_bytes())).status_code == 201
        r = await upload(world.client, world.a2, png_bytes())  # 3 * one > 2 * one + 10
        assert r.status_code == 413
        assert r.json()["code"] == "payload_too_large"
        assert "quota" in r.json()["detail"]
        assert len(stored_files(media_dir)) == 2
        # The quota is per user, and voice audio counts towards the owner's total.
        assert (await upload(world.client, world.a1, png_bytes())).status_code == 201
        r = await upload_voice(world.client, world.a2, wav_bytes())
        assert r.status_code == 413
        assert len(await sql(world.db_url, "SELECT 1 FROM voice_notes")) == 0


class TestQuotaUnlimited:
    @pytest.fixture
    def make_settings(  # type: ignore[override]
        self, make_settings: Callable[..., Settings]
    ) -> Callable[..., Settings]:
        def _make(**overrides: object) -> Settings:
            return make_settings(media_quota_bytes=0, upload_rate_per_hour=50, **overrides)

        return _make

    async def test_zero_means_unlimited(self, world: World) -> None:
        for _ in range(5):
            assert (await upload(world.client, world.a2, png_bytes())).status_code == 201


async def test_space_less_upload_needs_some_membership(world: World) -> None:
    await insert_user(world.db_url, LONELY, "lonely")
    lonely = await login(world.client, LONELY)
    r = await upload(world.client, lonely, png_bytes())
    assert r.status_code == 403
    assert r.json()["code"] == "forbidden_role"
    r = await upload_voice(world.client, lonely, wav_bytes())
    assert r.status_code == 403
    # Any role in any live space is enough (viewer), and so is superadmin.
    assert (await upload(world.client, world.a3, png_bytes())).status_code == 201
    assert (await upload(world.client, world.admin, png_bytes())).status_code == 201


async def test_space_less_upload_ignores_deleted_spaces(world: World) -> None:
    await sql(world.db_url, "UPDATE spaces SET deleted_at = now() WHERE id = :i", i=world.space_b)
    r = await upload(world.client, world.b1, png_bytes())
    assert r.status_code == 403


# ---- orphan voice GC ---------------------------------------------------------------------


async def _two_voices(world: World) -> tuple[str, str]:
    """One voice linked to a message, one orphan; both made 2 days old."""
    ch = next(
        c["id"]
        for c in (await world.call("GET", f"/v1/spaces/{world.space_a}/channels", world.a1)).json()[
            "items"
        ]
        if c["kind"] == "general"
    )
    linked = (
        await upload_voice(world.client, world.a1, wav_bytes(), space_id=world.space_a)
    ).json()["id"]
    orphan = (
        await upload_voice(world.client, world.a1, wav_bytes(), space_id=world.space_a)
    ).json()["id"]
    r = await world.call(
        "POST", f"/v1/channels/{ch}/messages", world.a1, json={"body": "hi", "voice_id": linked}
    )
    assert r.status_code == 201, r.text
    await sql(world.db_url, "UPDATE voice_notes SET created_at = now() - interval '2 days'")
    return linked, orphan


async def test_orphan_voice_gc_dry_run_then_apply(world: World, media_dir: Path) -> None:
    linked, orphan = await _two_voices(world)
    assert len(stored_files(media_dir)) == 2
    async with world.client.app.state.sessionmaker() as db:  # type: ignore[attr-defined]
        young = await collect_orphan_voice(db, str(media_dir), older_than=timedelta(days=3))
        assert young.count == 0
        dry = await collect_orphan_voice(db, str(media_dir), older_than=timedelta(hours=24))
        assert (dry.count, dry.applied) == (1, False)
        assert len(stored_files(media_dir)) == 2
        done = await collect_orphan_voice(
            db, str(media_dir), older_than=timedelta(hours=24), apply=True
        )
        assert (done.count, done.applied) == (1, True)
    assert len(stored_files(media_dir)) == 1
    rows = await sql(world.db_url, "SELECT id FROM voice_notes")
    assert [str(r[0]) for r in rows] == [linked]
    assert orphan not in {str(r[0]) for r in rows}
    assert len(await sql(world.db_url, "SELECT 1 FROM attachments")) == 1


async def test_cli_orphan_voice_is_opt_in(
    world: World,
    media_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await _two_voices(world)
    settings = world.client.app.state.settings  # type: ignore[attr-defined]
    monkeypatch.setattr("app.cli.get_settings", lambda: settings)

    def run(*args: str) -> str:
        assert cli_main(["media-gc", *args]) == 0
        return capsys.readouterr().out

    import asyncio

    out = await asyncio.to_thread(run, "--apply")  # flag absent: voice untouched
    assert "orphan" not in out
    assert len(await sql(world.db_url, "SELECT 1 FROM voice_notes")) == 2
    out = await asyncio.to_thread(run, "--orphan-voice-hours", "24")  # dry-run by default
    assert "would delete 1 orphan voice note" in out
    out = await asyncio.to_thread(run, "--apply", "--dry-run", "--orphan-voice-hours", "24")
    assert "would delete 1 orphan voice note" in out
    assert len(await sql(world.db_url, "SELECT 1 FROM voice_notes")) == 2
    out = await asyncio.to_thread(run, "--apply", "--orphan-voice-hours", "24")
    assert "deleted 1 orphan voice note" in out
    assert len(await sql(world.db_url, "SELECT 1 FROM voice_notes")) == 1
