from __future__ import annotations

import asyncio
from pathlib import Path

import asyncpg  # type: ignore[import-untyped]
from alembic import command
from alembic.config import Config

BACKEND_DIR = Path(__file__).resolve().parents[2]


def _cfg(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


async def _columns(url: str) -> dict[str, str]:
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        rows = await conn.fetch(
            "SELECT column_name, is_nullable FROM information_schema.columns "
            "WHERE table_name = 'work_items' AND column_name IN ('origin', 'created_by')"
        )
        return {r["column_name"]: r["is_nullable"] for r in rows}
    finally:
        await conn.close()


async def test_plane_mirror_up_down_up(db_url: str) -> None:
    cfg = _cfg(db_url)
    await asyncio.to_thread(command.downgrade, cfg, "0010_events")
    assert await _columns(db_url) == {"created_by": "NO"}
    await asyncio.to_thread(command.upgrade, cfg, "head")
    assert await _columns(db_url) == {"created_by": "YES", "origin": "NO"}
