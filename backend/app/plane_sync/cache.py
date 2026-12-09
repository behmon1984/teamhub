"""Issue read cache: turn Plane work items (REST or webhook shape) into ``issue_cache`` rows.

Webhook ``data`` is Plane's expanded serializer (``state``/``labels``/``assignees`` may be ids or
objects) while REST returns ids, so parsing works on plain dicts and resolves state/label names
through a small per-project metadata cache when only ids are present.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import case, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CycleCache, IssueCache, Project
from app.plane.client import PlaneClient
from app.plane.errors import PlaneError, PlaneNotFoundError
from app.plane_sync import mirror
from app.plane_sync.service import now

META_TTL = 300.0


@dataclass
class ProjectMeta:
    states: dict[str, tuple[str, str]] = field(default_factory=dict)  # id -> (name, group)
    labels: dict[str, str] = field(default_factory=dict)  # id -> name
    loaded_at: float = field(default_factory=time.monotonic)


_META: dict[tuple[UUID, str], ProjectMeta] = {}


async def load_meta(
    client: PlaneClient, space_id: UUID, plane_project_id: UUID, *, force: bool = False
) -> ProjectMeta:
    key = (space_id, str(plane_project_id))
    cached = _META.get(key)
    if cached is not None and not force and time.monotonic() - cached.loaded_at < META_TTL:
        return cached
    meta = ProjectMeta()
    async for state in client.iter_states(plane_project_id):
        meta.states[str(state.id)] = (state.name, state.group)
    async for label in client.iter_labels(plane_project_id):
        meta.labels[str(label.id)] = label.name
    _META[key] = meta
    return meta


def ref_id(value: Any) -> str | None:
    """Id of a reference that may be a bare id or an expanded object."""
    if isinstance(value, dict):
        value = value.get("id")
    return str(value).lower() if value else None


def needs_meta(data: dict[str, Any]) -> bool:
    state = data.get("state")
    if state and not (isinstance(state, dict) and state.get("name") and state.get("group")):
        return True
    return any(not isinstance(x, dict) for x in data.get("labels") or [])


def _parse_dt(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=now().tzinfo)


def _parse_date(value: Any) -> date | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def issue_values(data: dict[str, Any], meta: ProjectMeta | None) -> dict[str, Any] | None:
    """Column values for an issue dict, or None when it has no usable id/name."""
    issue_id = ref_id(data.get("id"))
    name = data.get("name")
    if not issue_id or not isinstance(name, str):
        return None
    state = data.get("state")
    state_id = ref_id(state)
    state_name = state.get("name") if isinstance(state, dict) else None
    state_group = state.get("group") if isinstance(state, dict) else None
    if (
        state_id
        and meta is not None
        and state_id in meta.states
        and not (state_name and state_group)
    ):
        state_name, state_group = meta.states[state_id]
    label_names: list[str] = []
    for lab in data.get("labels") or []:
        if isinstance(lab, dict) and lab.get("name"):
            label_names.append(str(lab["name"]))
        elif meta is not None and (lid := ref_id(lab)) and lid in meta.labels:
            label_names.append(meta.labels[lid])
    assignees = [a for a in (ref_id(x) for x in data.get("assignees") or []) if a]
    sequence = data.get("sequence_id")
    updated_at = _parse_dt(data.get("updated_at"))
    completed_at = None
    if state_group == "completed":
        completed_at = _parse_dt(data.get("completed_at")) or updated_at or now()
    return {
        "plane_issue_id": issue_id,
        "sequence_id": sequence if isinstance(sequence, int) else None,
        "name": name,
        "state_id": state_id,
        "state_name": state_name,
        "state_group": state_group,
        "priority": data.get("priority") if isinstance(data.get("priority"), str) else None,
        "plane_assignee_ids": assignees,
        "label_names": label_names,
        "cycle_id": ref_id(data.get("cycle_id") or data.get("cycle")),
        "due_date": _parse_date(data.get("target_date")),
        "plane_updated_at": updated_at,
        "completed_at": completed_at,
    }


async def find_project(db: AsyncSession, space_id: UUID, plane_project_id: str) -> Project | None:
    return await db.scalar(
        select(Project).where(
            Project.space_id == space_id,
            Project.deleted_at.is_(None),
            func.lower(Project.plane_project_id) == plane_project_id.lower(),
        )
    )


async def upsert_issue(
    db: AsyncSession, space_id: UUID, project_id: UUID, values: dict[str, Any]
) -> None:
    """Idempotent upsert; an older ``plane_updated_at`` never overwrites a newer cached row.

    Flushes only; the caller commits.
    """
    stmt = insert(IssueCache).values(
        space_id=space_id, project_id=project_id, synced_at=func.now(), **values
    )
    update: dict[str, Any] = {
        c: stmt.excluded[c]
        for c in (
            "project_id",
            "sequence_id",
            "name",
            "state_id",
            "state_name",
            "state_group",
            "priority",
            "plane_assignee_ids",
            "label_names",
            "cycle_id",
            "due_date",
            "plane_updated_at",
            "synced_at",
        )
    }
    # Keep the first completion time while the item stays completed; clear it on reopen.
    update["completed_at"] = case(
        (
            stmt.excluded.state_group == "completed",
            func.coalesce(IssueCache.completed_at, stmt.excluded.completed_at),
        ),
        (stmt.excluded.state_group.is_(None), IssueCache.completed_at),
        else_=None,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[IssueCache.space_id, IssueCache.plane_issue_id],
        set_=update,
        where=(
            IssueCache.plane_updated_at.is_(None)
            | stmt.excluded.plane_updated_at.is_(None)
            | (stmt.excluded.plane_updated_at >= IssueCache.plane_updated_at)
        ),
    )
    await db.execute(stmt)


async def sync_cycles(
    db: AsyncSession, client: PlaneClient, space_id: UUID, project: Project, plane_project_id: UUID
) -> int:
    """Mirror the project's (non-archived) Plane cycles into ``cycle_cache``. Flushes only."""
    seen: set[str] = set()
    async for cycle in client.iter_cycles(plane_project_id):
        cid = str(cycle.id).lower()
        seen.add(cid)
        values = {
            "project_id": project.id,
            "name": cycle.name[:255],
            "start_date": cycle.start_date.date() if cycle.start_date else None,
            "end_date": cycle.end_date.date() if cycle.end_date else None,
        }
        stmt = insert(CycleCache).values(
            space_id=space_id, plane_cycle_id=cid, synced_at=func.now(), **values
        )
        await db.execute(
            stmt.on_conflict_do_update(
                index_elements=[CycleCache.space_id, CycleCache.plane_cycle_id],
                set_={**{k: stmt.excluded[k] for k in values}, "synced_at": func.now()},
            )
        )
    stale = delete(CycleCache).where(
        CycleCache.space_id == space_id, CycleCache.project_id == project.id
    )
    if seen:
        stale = stale.where(CycleCache.plane_cycle_id.not_in(seen))
    await db.execute(stale)
    return len(seen)


async def delete_issue(db: AsyncSession, space_id: UUID, plane_issue_id: str) -> None:
    await mirror.cancel_mirrored(db, space_id, [plane_issue_id])
    await db.execute(
        delete(IssueCache).where(
            IssueCache.space_id == space_id,
            IssueCache.plane_issue_id == plane_issue_id.lower(),
        )
    )


async def upsert_from_dict(
    db: AsyncSession,
    client: PlaneClient | None,
    space_id: UUID,
    project: Project,
    data: dict[str, Any],
) -> bool:
    """Resolve names (best effort) and upsert. Returns False if the dict was unusable."""
    meta: ProjectMeta | None = None
    if client is not None and needs_meta(data) and project.plane_project_id:
        try:
            meta = await load_meta(client, space_id, UUID(project.plane_project_id))
        except (PlaneError, ValueError):
            meta = None  # names stay NULL; the next reconcile fills them in
    values = issue_values(data, meta)
    if values is None:
        return False
    await upsert_issue(db, space_id, project.id, values)
    return True


async def refresh_issue(
    db: AsyncSession,
    client: PlaneClient,
    space_id: UUID,
    plane_project_id: UUID,
    plane_issue_id: UUID,
) -> IssueCache | None:
    """Re-read one issue from Plane into the cache (T8 calls this after a write).

    Returns the cached row, or None when the project is not mapped to this space or the issue
    no longer exists in Plane (the cache row is then removed). Flushes only; caller commits.
    """
    project = await find_project(db, space_id, str(plane_project_id))
    if project is None:
        return None
    try:
        item = await client.get_work_item(plane_project_id, plane_issue_id)
    except PlaneNotFoundError:
        await delete_issue(db, space_id, str(plane_issue_id))
        return None
    await upsert_from_dict(db, client, space_id, project, item.model_dump(mode="json"))
    await db.flush()
    return await db.get(IssueCache, (space_id, str(plane_issue_id).lower()), populate_existing=True)
