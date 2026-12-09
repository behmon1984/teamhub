from __future__ import annotations

import asyncpg  # type: ignore[import-untyped]
import pytest
from alembic import command
from conftest import alembic_config

from app.auth.phone import mask_phone, normalize_phone
from app.cli import main

TABLES = {
    "users",
    "auth_sessions",
    "refresh_tokens",
    "otp_challenges",
    "rate_events",
    "spaces",
    "space_members",
    "projects",
    "project_members",
    "invitations",
    "attachments",
    "voice_notes",
    "stt_jobs",
    "plane_links",
    "user_plane_map",
    "plane_events",
    "issue_cache",
}


async def _tables(url: str) -> set[str]:
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        rows = await conn.fetch(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        )
    finally:
        await conn.close()
    return {r["table_name"] for r in rows}


async def test_alembic_up_down_up(db_url: str) -> None:
    import asyncio

    # Emptied tables: downgrading past 0014 refuses rows without a phone.
    migrated_db_url = db_url
    cfg = alembic_config(migrated_db_url)
    # Alembic's async env uses asyncio.run, so run each step in a worker thread.
    for step, args in (("downgrade", "base"), ("upgrade", "head"), ("downgrade", "base")):
        await asyncio.to_thread(getattr(command, step), cfg, args)
        tables = await _tables(migrated_db_url)
        assert (TABLES <= tables) is (step == "upgrade")
    await asyncio.to_thread(command.upgrade, cfg, "head")
    assert TABLES <= await _tables(migrated_db_url)


def test_phone_helpers() -> None:
    assert normalize_phone("+98 912 345 6789") == "09123456789"
    assert normalize_phone("۰۹۱۲۳۴۵۶۷۸۹") == "09123456789"
    assert mask_phone("09123456789") == "0912***6789"
    for bad in ("9123456789", "0812345678", "091234567890", "0912345678a"):
        with pytest.raises(ValueError):
            normalize_phone(bad)


async def test_cli_create_superadmin_idempotent(
    db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import asyncio

    from app.config import get_settings

    monkeypatch.setenv("TEAMHUB_DATABASE_URL", db_url)
    get_settings.cache_clear()
    args = ["create-superadmin", "--phone", "09121110000", "--name", "Boss"]
    # main() calls asyncio.run, so it must run outside this test's event loop
    assert await asyncio.to_thread(main, args) == 0
    assert await asyncio.to_thread(main, args) == 0
    assert capsys.readouterr().out.split() == ["created", "exists"]
    conn = await asyncpg.connect(db_url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        row = await conn.fetchrow("SELECT is_superadmin FROM users WHERE phone = '09121110000'")
    finally:
        await conn.close()
    assert row["is_superadmin"] is True
