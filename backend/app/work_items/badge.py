"""WorkItemBadge payloads (message badge, ``work_item.updated`` event)."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import IssueCache, WorkItem

STATE_GROUPS = ("backlog", "unstarted", "started", "completed", "cancelled")
DEFAULT_STATE_NAMES = {
    "backlog": "Backlog",
    "unstarted": "Todo",
    "started": "In Progress",
    "completed": "Done",
    "cancelled": "Cancelled",
}
PRIORITIES = ("urgent", "high", "medium", "low")


def norm_group(value: str | None) -> str:
    return value if value in STATE_GROUPS else "backlog"


def mirror_state(item: WorkItem, cache: IssueCache | None) -> tuple[str, str]:
    """``(state_group, state_name)``: Plane's cached state wins, else the local fallback."""
    if cache is not None and cache.state_group:
        group = norm_group(cache.state_group)
        return group, cache.state_name or DEFAULT_STATE_NAMES[group]
    group = norm_group(item.local_state_group)
    return group, DEFAULT_STATE_NAMES[group]


def mirror_priority(item: WorkItem, cache: IssueCache | None) -> str:
    if cache is not None and cache.priority in PRIORITIES:
        return str(cache.priority)
    return item.priority.value


async def cache_for(db: AsyncSession, items: Iterable[WorkItem]) -> dict[uuid.UUID, IssueCache]:
    keys = {(i.space_id, i.plane_issue_id): i.id for i in items if i.plane_issue_id}
    if not keys:
        return {}
    rows = await db.scalars(
        select(IssueCache).where(
            IssueCache.plane_issue_id.in_({k[1] for k in keys}),
            IssueCache.space_id.in_({k[0] for k in keys}),
        )
    )
    out: dict[uuid.UUID, IssueCache] = {}
    for row in rows:
        wid = keys.get((row.space_id, row.plane_issue_id))
        if wid is not None:
            out[wid] = row
    return out


def badge_for(item: WorkItem, cache: IssueCache | None) -> dict[str, Any]:
    group, name = mirror_state(item, cache)
    seq = (cache.sequence_id if cache is not None else None) or item.plane_sequence_id
    badge: dict[str, Any] = {
        "id": str(item.id),
        "plane_issue_id": item.plane_issue_id,
        "priority": mirror_priority(item, cache),
        "state_group": group,
        "state_name": name,
    }
    if seq is not None:
        badge["sequence_id"] = str(seq)
    return badge


async def load_badges(
    db: AsyncSession, ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, dict[str, Any]]:
    wanted = set(ids)
    if not wanted:
        return {}
    items = list(await db.scalars(select(WorkItem).where(WorkItem.id.in_(wanted))))
    caches = await cache_for(db, items)
    return {i.id: badge_for(i, caches.get(i.id)) for i in items}
