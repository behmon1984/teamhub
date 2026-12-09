from __future__ import annotations

import asyncio
from pathlib import Path

import asyncpg  # type: ignore[import-untyped]
from alembic import command
from alembic.config import Config

BACKEND_DIR = Path(__file__).resolve().parents[2]
TABLES = {"mcp_tokens", "audit_log"}


def _cfg(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


async def _state(url: str) -> tuple[set[str], bool]:
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        tables = {
            r["table_name"]
            for r in await conn.fetch("SELECT table_name FROM information_schema.tables")
        }
        via = await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'messages' AND column_name = 'via'"
        )
    finally:
        await conn.close()
    return tables, bool(via)


async def test_mcp_up_down_up(db_url: str) -> None:
    cfg = _cfg(db_url)
    await asyncio.to_thread(command.downgrade, cfg, "0010_events")
    tables, via = await _state(db_url)
    assert not TABLES & tables and not via
    await asyncio.to_thread(command.upgrade, cfg, "head")
    tables, via = await _state(db_url)
    assert TABLES <= tables and via
