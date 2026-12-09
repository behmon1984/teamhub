from __future__ import annotations

import asyncio
from pathlib import Path

import asyncpg  # type: ignore[import-untyped]
from alembic import command
from alembic.config import Config

BACKEND_DIR = Path(__file__).resolve().parents[2]
MESSAGING_TABLES = {"channels", "messages", "message_mentions", "channel_reads"}


def alembic_config(url: str) -> Config:
    cfg = Config()  # no ini file: avoids fileConfig() resetting logging
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


def _dsn(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


async def _tables(url: str) -> set[str]:
    conn = await asyncpg.connect(_dsn(url))
    try:
        rows = await conn.fetch("SELECT table_name FROM information_schema.tables")
    finally:
        await conn.close()
    return {r["table_name"] for r in rows}


async def test_messaging_up_down_up_and_backfill(db_url: str) -> None:
    cfg = alembic_config(db_url)
    await asyncio.to_thread(command.downgrade, cfg, "0003_tenancy")
    assert not MESSAGING_TABLES & await _tables(db_url)

    # Rows that exist before the messaging migration get their channels.
    conn = await asyncpg.connect(_dsn(db_url))
    try:
        sid = await conn.fetchval("INSERT INTO spaces (name, slug) VALUES ('S', 's') RETURNING id")
        await conn.execute("INSERT INTO projects (space_id, name, slug) VALUES ($1, 'P', 'p')", sid)
    finally:
        await conn.close()

    await asyncio.to_thread(command.upgrade, cfg, "head")
    assert MESSAGING_TABLES <= await _tables(db_url)
    conn = await asyncpg.connect(_dsn(db_url))
    try:
        rows = await conn.fetch("SELECT kind::text AS kind, name, project_id FROM channels")
    finally:
        await conn.close()
    assert sorted((r["kind"], r["name"]) for r in rows) == [
        ("general", "General"),
        ("project", "P"),
    ]
    assert next(r for r in rows if r["kind"] == "project")["project_id"] is not None

    await asyncio.to_thread(command.downgrade, cfg, "base")
    assert not MESSAGING_TABLES & await _tables(db_url)
    await asyncio.to_thread(command.upgrade, cfg, "head")
    assert MESSAGING_TABLES <= await _tables(db_url)
