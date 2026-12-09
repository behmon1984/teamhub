from __future__ import annotations

import asyncio
from pathlib import Path

import asyncpg  # type: ignore[import-untyped]
from alembic import command
from alembic.config import Config

BACKEND_DIR = Path(__file__).resolve().parents[2]
TABLES = {"notifications", "notification_prefs", "push_subscriptions", "notification_deliveries"}


def _cfg(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


async def _tables(url: str) -> set[str]:
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        rows = await conn.fetch("SELECT table_name FROM information_schema.tables")
    finally:
        await conn.close()
    return {r["table_name"] for r in rows}


async def test_notifications_up_down_up(db_url: str) -> None:
    cfg = _cfg(db_url)
    await asyncio.to_thread(command.downgrade, cfg, "0008_work_items")
    assert not TABLES & await _tables(db_url)
    await asyncio.to_thread(command.upgrade, cfg, "head")
    assert TABLES <= await _tables(db_url)


async def test_prefs_defaults(db_url: str) -> None:
    conn = await asyncpg.connect(db_url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        user = await conn.fetchval(
            "INSERT INTO users (phone, name) VALUES ('09129999999', 'x') RETURNING id"
        )
        await conn.execute("INSERT INTO notification_prefs (user_id) VALUES ($1)", user)
        row = await conn.fetchrow("SELECT * FROM notification_prefs WHERE user_id = $1", user)
    finally:
        await conn.close()
    assert row["in_app"] and row["email"] and row["web_push"]
    assert set(row["events"]) == {
        "mention",
        "assigned",
        "status_changed",
        "comment",
        "bug_reported",
        "handover",
        "digest",
        "voice_failed",
    }
