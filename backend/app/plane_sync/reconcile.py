"""Reconcile job: repair missed webhooks by re-reading recently changed Plane issues.

Plane 1.4.2 has no ``updated_since`` filter, so each project is paged by ``-updated_at`` and the
scan stops at the first item older than ``last_reconcile_at - 10 min``. If a page ever shows the
order is NOT descending (the server ignored ``order_by``), early stop is abandoned for that
project and the whole list is scanned. Only a complete scan can detect deletions (items absent
from Plane), so ``full=True`` (CLI ``--full``) exists for that.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.events import record_event
from app.models import IssueCache, PlaneLink, Project, Space, UserPlaneMap
from app.plane.client import PlaneClient
from app.plane.errors import PlaneNotFoundError
from app.plane.models import WorkItem
from app.plane_sync import cache, mirror
from app.plane_sync.service import (
    PlaneEnv,
    PlaneNotLinked,
    decrypt_api_key,
    error_summary,
    make_client,
    now,
)

log = logging.getLogger("teamhub.plane_sync")

OVERLAP = timedelta(minutes=10)


@dataclass
class ReconcileResult:
    projects: int = 0
    upserted: int = 0
    deleted: int = 0
    mapped: int = 0
    mirrored: int = 0
    full_scan: bool = False
    error: str | None = None


async def _scan_project(
    db: AsyncSession,
    client: PlaneClient,
    space_id: UUID,
    project: Project,
    plane_project_id: UUID,
    cutoff: datetime | None,
    result: ReconcileResult,
) -> None:
    await cache.load_meta(client, space_id, plane_project_id, force=True)
    with contextlib.suppress(PlaneNotFoundError):  # cycles disabled for the project: no cycle
        await cache.sync_cycles(db, client, space_id, project, plane_project_id)
    seen: set[str] = set()
    ordered = True
    previous: datetime | None = None
    stopped = False
    items = cast(
        "AsyncGenerator[WorkItem, None]",
        client.iter_work_items(plane_project_id, order_by="-updated_at"),
    )
    async with contextlib.aclosing(items):
        async for item in items:
            updated = item.updated_at
            if updated is not None:
                if previous is not None and updated > previous:
                    ordered = False
                previous = updated
                if cutoff is not None and ordered and updated < cutoff:
                    stopped = True
                    break
            data = item.model_dump(mode="json")
            if await cache.upsert_from_dict(db, client, space_id, project, data):
                result.upserted += 1
                seen.add(str(item.id).lower())
                await db.flush()
                if await mirror.mirror_issue_data(db, space_id, project, data):
                    result.mirrored += 1
    if not stopped:
        result.full_scan = True
        stale = delete(IssueCache).where(
            IssueCache.space_id == space_id, IssueCache.project_id == project.id
        )
        if seen:
            stale = stale.where(IssueCache.plane_issue_id.not_in(seen))
        stale_ids = select(IssueCache.plane_issue_id).where(
            IssueCache.space_id == space_id, IssueCache.project_id == project.id
        )
        if seen:
            stale_ids = stale_ids.where(IssueCache.plane_issue_id.not_in(seen))
        await mirror.cancel_mirrored(db, space_id, list(await db.scalars(stale_ids)))
        removed = cast("CursorResult[Any]", await db.execute(stale))
        result.deleted += removed.rowcount or 0
    await db.commit()


async def _map_accepted_invitations(
    db: AsyncSession, client: PlaneClient, space_id: UUID, result: ReconcileResult
) -> None:
    pending = list(
        await db.scalars(
            select(UserPlaneMap).where(
                UserPlaneMap.space_id == space_id,
                UserPlaneMap.plane_member_id.is_(None),
                UserPlaneMap.plane_member_email.is_not(None),
            )
        )
    )
    if not pending:
        return
    by_email = {
        m.email.lower(): str(m.id) for m in await client.list_workspace_members() if m.email
    }
    for row in pending:
        member_id = by_email.get((row.plane_member_email or "").lower())
        if member_id is not None:
            row.plane_member_id = member_id
            result.mapped += 1
    await db.commit()


async def reconcile_space(
    sessionmaker: async_sessionmaker[AsyncSession],
    env: PlaneEnv,
    space_id: UUID,
    *,
    full: bool = False,
) -> ReconcileResult:
    """Reconcile one space. Failures are recorded in ``plane_links.last_error`` and returned in
    ``result.error`` (never raised), so one bad space cannot stop the others."""
    result = ReconcileResult()
    async with sessionmaker() as db:
        link = await db.get(PlaneLink, space_id)
        if link is None:
            raise PlaneNotLinked
        started = now()
        cutoff = (
            None if full or link.last_reconcile_at is None else link.last_reconcile_at - OVERLAP
        )
        client = make_client(
            env, space_id, link.workspace_slug, decrypt_api_key(env.settings, link)
        )
        error: str | None = None
        try:
            rows = (
                await db.execute(
                    select(Project).where(
                        Project.space_id == space_id,
                        Project.deleted_at.is_(None),
                        Project.plane_project_id.is_not(None),
                    )
                )
            ).scalars()
            for project in list(rows):
                try:
                    plane_project_id = UUID(project.plane_project_id or "")
                except ValueError:
                    continue
                await _scan_project(db, client, space_id, project, plane_project_id, cutoff, result)
                result.projects += 1
            await _map_accepted_invitations(db, client, space_id, result)
        except Exception as exc:
            await db.rollback()
            error = error_summary(exc)
            log.warning(
                "plane reconcile failed",
                extra={"space_id": str(space_id), "error_type": type(exc).__name__},
            )
        finally:
            await client.aclose()
        values: dict[str, object] = {"last_error": error}
        if error is None:
            values["last_reconcile_at"] = started
        await db.execute(update(PlaneLink).where(PlaneLink.space_id == space_id).values(**values))
        record_event(
            db,
            space_id,
            "reconcile",
            "reconcile.failed" if error else "reconcile.completed",
            (
                f"Reconcile failed ({error.split(':', 1)[0]})"
                if error
                else f"Reconcile done: {result.upserted} updated, {result.deleted} removed"
            ),
            {
                "projects": result.projects,
                "upserted": result.upserted,
                "deleted": result.deleted,
                "mapped": result.mapped,
                "full_scan": result.full_scan,
                "error_type": error.split(":", 1)[0] if error else None,
            },
        )
        await db.commit()
        result.error = error
    return result


async def reconcile_all(
    sessionmaker: async_sessionmaker[AsyncSession], env: PlaneEnv, *, full: bool = False
) -> dict[UUID, ReconcileResult]:
    async with sessionmaker() as db:
        space_ids = list(
            await db.scalars(
                select(PlaneLink.space_id)
                .join(Space, Space.id == PlaneLink.space_id)
                .where(Space.deleted_at.is_(None))
            )
        )
    return {sid: await reconcile_space(sessionmaker, env, sid, full=full) for sid in space_ids}


async def reconcile_loop(
    sessionmaker: async_sessionmaker[AsyncSession], env: PlaneEnv, interval: float
) -> None:
    """Run forever (cancelled on shutdown): once at boot, then every ``interval`` seconds."""
    while True:
        try:
            await reconcile_all(sessionmaker, env)
        except Exception as exc:
            log.error("plane reconcile loop error", extra={"error_type": type(exc).__name__})
        await asyncio.sleep(interval)
