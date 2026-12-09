from __future__ import annotations

import asyncio
from pathlib import Path

import asyncpg  # type: ignore[import-untyped]
from alembic import command
from alembic.config import Config

BACKEND_DIR = Path(__file__).resolve().parents[2]
TABLES = {"notes", "todos"}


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


async def test_notes_todos_up_down_up(db_url: str) -> None:
    cfg = _cfg(db_url)
    await asyncio.to_thread(command.downgrade, cfg, "0008_work_items")
    assert not TABLES & await _tables(db_url)
    await asyncio.to_thread(command.upgrade, cfg, "head")
    assert TABLES <= await _tables(db_url)
