from __future__ import annotations

import asyncio
from pathlib import Path

import asyncpg  # type: ignore[import-untyped]
from alembic import command
from alembic.config import Config

BACKEND_DIR = Path(__file__).resolve().parents[2]
TABLES = {"events", "cycle_cache"}


def _cfg(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


async def _fetch(url: str, query: str) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        return list(await conn.fetch(query))
    finally:
        await conn.close()


async def _exec(url: str, query: str) -> None:
    conn = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        await conn.execute(query)
    finally:
        await conn.close()


async def _tables(url: str) -> set[str]:
    rows = await _fetch(url, "SELECT table_name FROM information_schema.tables")
    return {r["table_name"] for r in rows}


async def test_events_up_down_up_with_completed_at_backfill(db_url: str) -> None:
    cfg = _cfg(db_url)
    await asyncio.to_thread(command.downgrade, cfg, "0008_work_items")
    assert not TABLES & await _tables(db_url)
    await _exec(
        db_url,
        """
        WITH s AS (INSERT INTO spaces (name, slug) VALUES ('S', 's-mig') RETURNING id),
        p AS (INSERT INTO projects (space_id, name, slug)
              SELECT id, 'P', 'p-mig' FROM s RETURNING id, space_id)
        INSERT INTO issue_cache (space_id, plane_issue_id, project_id, name, state_group,
                                 plane_updated_at)
        SELECT space_id, 'done-1', id, 'Done one', 'completed',
               TIMESTAMPTZ '2026-11-10T12:00:00Z' FROM p
        UNION ALL
        SELECT space_id, 'open-1', id, 'Open one', 'started', TIMESTAMPTZ '2026-11-10T12:00:00Z'
        FROM p
        """,
    )
    await asyncio.to_thread(command.upgrade, cfg, "head")
    assert TABLES <= await _tables(db_url)
    rows = await _fetch(
        db_url, "SELECT plane_issue_id, completed_at FROM issue_cache ORDER BY plane_issue_id"
    )
    got = {r["plane_issue_id"]: r["completed_at"] for r in rows}
    assert got["open-1"] is None
    assert got["done-1"] is not None and got["done-1"].isoformat().startswith("2026-11-10T12:00")
    # idempotent round trip
    await asyncio.to_thread(command.downgrade, cfg, "0008_work_items")
    await asyncio.to_thread(command.upgrade, cfg, "head")
    assert TABLES <= await _tables(db_url)
