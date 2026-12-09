"""The per-file cap is enforced while streaming to disk (small cap to keep the test fast)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from media_helpers import png_bytes, sql, stored_files, upload, wav_bytes
from tenancy_helpers import World

from app.config import Settings

CAP = 100_000


@pytest.fixture
def make_settings(make_settings: Callable[..., Settings]) -> Callable[..., Settings]:
    def _make(**overrides: object) -> Settings:
        return make_settings(media_max_bytes=CAP, **overrides)

    return _make


async def test_cap_exceeded_mid_stream_removes_partial_file(world: World, media_dir: Path) -> None:
    big = png_bytes() + b"\x00" * (CAP + 50_000)  # over the cap, inside the body allowance
    r = await upload(world.client, world.a2, big, space_id=world.space_a)
    assert r.status_code == 413, r.text
    assert r.json()["code"] == "payload_too_large"
    assert stored_files(media_dir) == []
    assert await sql(world.db_url, "SELECT 1 FROM attachments") == []


async def test_exactly_at_cap_is_accepted_and_one_byte_over_is_not(
    world: World, media_dir: Path
) -> None:
    exact = png_bytes() + b"\x00" * (CAP - len(png_bytes()))
    assert len(exact) == CAP
    assert (await upload(world.client, world.a2, exact, space_id=world.space_a)).status_code == 201
    r = await upload(world.client, world.a2, exact + b"\x00", space_id=world.space_a)
    assert r.status_code == 413
    assert len(stored_files(media_dir)) == 1


async def test_voice_cap(world: World, media_dir: Path) -> None:
    r = await upload(
        world.client,
        world.a2,
        wav_bytes(20) + b"\x00" * 10,
        path="/v1/voice",
        space_id=world.space_a,
    )
    assert r.status_code == 413
    assert stored_files(media_dir) == []
