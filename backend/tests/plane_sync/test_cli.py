from __future__ import annotations

import asyncio
import io
import uuid

import pytest
from plane_helpers import API_KEY, MASTER_KEY, SECRET, SENTINELS, FakePlane, no_sleep
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.cli import main
from app.config import Settings, get_settings
from app.models import PlaneLink, Space
from app.plane_sync.service import PlaneEnv, decrypt_api_key, decrypt_webhook_secret


@pytest.fixture
async def cli_env(db_url: str, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("TEAMHUB_DATABASE_URL", db_url)
    monkeypatch.setenv("TEAMHUB_MASTER_KEY", MASTER_KEY)
    monkeypatch.setenv("TEAMHUB_PLANE_BASE_URL", "https://plane.test")
    get_settings.cache_clear()
    engine = create_async_engine(db_url)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as db:
        space = Space(name="CLI Space", slug="cli-space")
        db.add(space)
        await db.commit()
        space_id = space.id
    plane = FakePlane()
    plane.add_project(str(uuid.uuid4()))
    env = PlaneEnv(get_settings(), transport=plane.transport(), sleep=no_sleep)
    yield plane, env, sm, space_id
    await engine.dispose()
    get_settings.cache_clear()


def _stdin(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(text))


async def test_plane_link_unlink_and_reconcile_cli(
    cli_env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],  # type: ignore[no-untyped-def]
) -> None:
    plane, env, sm, space_id = cli_env
    _stdin(monkeypatch, f"{API_KEY}\n{SECRET}\n")
    rc = await asyncio.to_thread(main, ["plane-link", "cli-space", "acme"], env=env)
    out = capsys.readouterr()
    assert rc == 0
    assert out.out.strip() == "linked cli-space to acme"
    for s in SENTINELS:
        assert s not in out.out + out.err
    async with sm() as db:
        link = (await db.scalars(select(PlaneLink))).one()
        assert link.space_id == space_id and link.workspace_slug == "acme"
        settings = env.settings
        assert decrypt_api_key(settings, link).get_secret_value() == API_KEY
        assert decrypt_webhook_secret(settings, link) == SECRET.encode()
        assert API_KEY.encode() not in link.api_key_enc

    rc = await asyncio.to_thread(main, ["plane-reconcile", "--space", "cli-space"], env=env)
    assert rc == 0 and "cli-space: ok" in capsys.readouterr().out
    rc = await asyncio.to_thread(main, ["plane-reconcile"], env=env)
    assert rc == 0 and capsys.readouterr().out.startswith("cli-space: ok")

    rc = await asyncio.to_thread(main, ["plane-unlink", "cli-space"], env=env)
    assert rc == 0 and capsys.readouterr().out.strip() == "unlinked cli-space"
    async with sm() as db:
        assert (await db.scalars(select(PlaneLink))).first() is None
    rc = await asyncio.to_thread(main, ["plane-reconcile", "--space", "cli-space"], env=env)
    assert rc == 1 and "not linked" in capsys.readouterr().err


async def test_plane_link_rejected_key_prints_no_secret(
    cli_env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],  # type: ignore[no-untyped-def]
) -> None:
    plane, env, sm, _ = cli_env
    plane.api_key = "a-different-key"
    _stdin(monkeypatch, f"{API_KEY}\n{SECRET}\n")
    rc = await asyncio.to_thread(main, ["plane-link", "cli-space", "acme"], env=env)
    out = capsys.readouterr()
    assert rc == 1
    assert out.err.strip() == "error: Plane rejected the link (PlaneAuthError)"
    for s in SENTINELS:
        assert s not in out.out + out.err
    async with sm() as db:
        assert (await db.scalars(select(PlaneLink))).first() is None


async def test_plane_link_unknown_space_and_short_stdin(
    cli_env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],  # type: ignore[no-untyped-def]
) -> None:
    _, env, _, _ = cli_env
    _stdin(monkeypatch, f"{API_KEY}\n{SECRET}\n")
    assert await asyncio.to_thread(main, ["plane-link", "nope", "acme"], env=env) == 1
    assert "unknown space" in capsys.readouterr().err
    _stdin(monkeypatch, f"{API_KEY}\n")
    assert await asyncio.to_thread(main, ["plane-link", "cli-space", "acme"], env=env) == 1
    assert "two stdin lines" in capsys.readouterr().err


async def test_plane_link_requires_master_key(
    cli_env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],  # type: ignore[no-untyped-def]
) -> None:
    plane, _, _, _ = cli_env
    monkeypatch.delenv("TEAMHUB_MASTER_KEY")
    get_settings.cache_clear()
    env = PlaneEnv(Settings(), transport=plane.transport(), sleep=no_sleep)  # type: ignore[call-arg]
    _stdin(monkeypatch, f"{API_KEY}\n{SECRET}\n")
    rc = await asyncio.to_thread(main, ["plane-link", "cli-space", "acme"], env=env)
    assert rc == 1 and "master_key is not configured" in capsys.readouterr().err
