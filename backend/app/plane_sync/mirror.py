"""Plane -> TeamHub mirroring of work items (T12b, ADR-0002: Plane is the source of truth).

Every issue of a linked project gets a TeamHub ``work_items`` row (``origin='plane'``), so
progress lists, the weekly digest, the app and MCP can reference issues that were filed
directly in Plane. Mirroring never notifies anyone and never calls Plane.

Rules:
* Idempotent and race-safe: ``INSERT ... ON CONFLICT DO NOTHING`` on
  ``uq_work_items_space_plane_issue`` (webhook + reconcile may run at the same time).
* Items created through TeamHub (``origin='teamhub'``) are never modified here.
* Issues created by TeamHub itself (``external_source == "teamhub"``) are skipped by
  :func:`mirror_issue_data`: the creating request inserts its own row, and mirroring first would
  make that insert fail.
* A deleted Plane issue marks its Plane-originated item ``cancelled`` (local state, sync
  ``local_only``); a TeamHub-created item keeps its previous behaviour.
"""

from __future__ import annotations

import html
import re
import uuid
from collections.abc import Collection, Iterable
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

from sqlalchemy import and_, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    IssueCache,
    Project,
    ProjectMember,
    SpaceMember,
    SyncState,
    User,
    UserPlaneMap,
    WorkItem,
    WorkItemKind,
    WorkPriority,
)

ORIGIN_PLANE = "plane"
MEMBER_LABEL_PREFIX = "\U0001f464 "
TITLE_MAX = 200
DESCRIPTION_MAX = 20000
_PRIORITIES = {p.value for p in WorkPriority}
_BLOCK_TAGS = {"p", "br", "div", "li", "ul", "ol", "tr", "blockquote", "pre"} | {
    f"h{i}" for i in range(1, 7)
}
_SKIP_TAGS = {"script", "style"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(value: str | None) -> str:
    """Plain text of Plane's ``description_html`` (tags dropped, never executed), <= 20k chars."""
    if not value:
        return ""
    parser = _TextExtractor()
    try:
        parser.feed(value[: DESCRIPTION_MAX * 4])
        parser.close()
        text = "".join(parser.parts)
    except Exception:  # malformed markup: fall back to a crude tag strip
        text = html.unescape(re.sub(r"<[^>]*>", " ", value))
    lines = [" ".join(line.split()) for line in text.replace("\r", "").split("\n")]
    out = "\n".join(line for line in lines if line)
    return out[:DESCRIPTION_MAX]


def kind_for(labels: Iterable[str]) -> WorkItemKind:
    return WorkItemKind.bug if any(x.lower() == "bug" for x in labels) else WorkItemKind.task


def priority_for(value: str | None) -> WorkPriority:
    return WorkPriority(value) if value in _PRIORITIES else WorkPriority.medium


async def _eligible(
    db: AsyncSession, project: Project, user_ids: Collection[uuid.UUID]
) -> set[uuid.UUID]:
    """Active space members who can see the project (same rule as the assignee check)."""
    if not user_ids:
        return set()
    stmt = (
        select(User.id)
        .join(SpaceMember, SpaceMember.user_id == User.id)
        .where(
            User.id.in_(user_ids),
            User.is_active.is_(True),
            SpaceMember.space_id == project.space_id,
        )
    )
    if project.hidden:
        stmt = stmt.where(
            exists().where(ProjectMember.project_id == project.id, ProjectMember.user_id == User.id)
        )
    return set(await db.scalars(stmt))


async def resolve_assignee(
    db: AsyncSession,
    space_id: uuid.UUID,
    project: Project,
    plane_assignee_ids: list[str],
    labels: list[str],
) -> uuid.UUID | None:
    """First Plane assignee mapped to an eligible TeamHub user, else the per-member label."""
    if plane_assignee_ids:
        rows = (
            await db.execute(
                select(UserPlaneMap.plane_member_id, UserPlaneMap.user_id).where(
                    UserPlaneMap.space_id == space_id,
                    UserPlaneMap.plane_member_id.in_(plane_assignee_ids),
                )
            )
        ).all()
        by_member = {(m or "").lower(): u for m, u in rows}
        ordered = [by_member[p.lower()] for p in plane_assignee_ids if p.lower() in by_member]
        ok = await _eligible(db, project, ordered)
        for uid in ordered:
            if uid in ok:
                return uid
    for label in labels:
        if not label.startswith(MEMBER_LABEL_PREFIX):
            continue
        name = label[len(MEMBER_LABEL_PREFIX) :].strip().lower()
        if not name:
            continue
        candidates = list(
            await db.scalars(
                select(User.id)
                .join(SpaceMember, SpaceMember.user_id == User.id)
                .where(SpaceMember.space_id == space_id, func.lower(User.name) == name)
            )
        )
        ok = await _eligible(db, project, candidates)
        if len(ok) == 1:
            return next(iter(ok))
    return None


async def ensure_mirrored_work_item(
    db: AsyncSession,
    space_id: uuid.UUID,
    project: Project,
    cache_row: IssueCache,
    *,
    description: str = "",
    created_at: datetime | None = None,
) -> bool:
    """Make sure the cached issue has a work item. Returns True when a new row was created.

    Flushes only; the caller commits. Existing rows: a Plane-originated item gets its title and
    kind refreshed (and is revived if it had been cancelled by a deletion); a TeamHub-created
    item is left untouched.
    """
    existing = await db.scalar(
        select(WorkItem).where(
            WorkItem.space_id == space_id, WorkItem.plane_issue_id == cache_row.plane_issue_id
        )
    )
    if existing is not None:
        _refresh_existing(existing, cache_row)
        return False
    labels = list(cache_row.label_names)
    assignee = await resolve_assignee(
        db, space_id, project, list(cache_row.plane_assignee_ids), labels
    )
    stamp = created_at or datetime.now(UTC)
    result = await db.execute(
        insert(WorkItem)
        .values(
            id=uuid.uuid4(),
            space_id=space_id,
            project_id=project.id,
            kind=kind_for(labels),
            title=cache_row.name[:TITLE_MAX] or "(untitled)",
            description=description[:DESCRIPTION_MAX],
            priority=priority_for(cache_row.priority),
            assignee_id=assignee,
            due_date=cache_row.due_date,
            plane_issue_id=cache_row.plane_issue_id,
            plane_sequence_id=cache_row.sequence_id,
            local_state_group="backlog",
            created_by=None,
            origin=ORIGIN_PLANE,
            created_at=stamp,
            updated_at=stamp,
            synced_at=cache_row.synced_at,
            sync_state=SyncState.synced,
        )
        .on_conflict_do_nothing(index_elements=[WorkItem.space_id, WorkItem.plane_issue_id])
        .returning(WorkItem.id)
    )
    return result.first() is not None


def _refresh_existing(item: WorkItem, cache_row: IssueCache) -> None:
    if item.origin != ORIGIN_PLANE:
        return
    changed = False
    title = cache_row.name[:TITLE_MAX]
    if title and item.title != title:
        item.title = title
        changed = True
    kind = kind_for(cache_row.label_names)
    if item.kind is not kind:
        item.kind = kind
        changed = True
    if item.sync_state is SyncState.local_only:  # re-appeared after a deletion
        item.sync_state = SyncState.synced
        item.local_state_group = "backlog"
        changed = True
    if changed:
        item.updated_at = datetime.now(UTC)


def _text(data: dict[str, Any], key: str) -> str | None:
    value = data.get(key)
    return value if isinstance(value, str) else None


def _parse_created(data: dict[str, Any]) -> datetime | None:
    raw = _text(data, "created_at")
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def is_teamhub_sourced(data: dict[str, Any]) -> bool:
    return data.get("external_source") == "teamhub"


async def mirror_issue_data(
    db: AsyncSession, space_id: uuid.UUID, project: Project, data: dict[str, Any]
) -> bool:
    """Mirror from a Plane payload (webhook ``data`` or REST item) once its cache row exists."""
    issue_id = data.get("id")
    if isinstance(issue_id, dict):
        issue_id = issue_id.get("id")
    if not issue_id or is_teamhub_sourced(data):
        return False
    row = await db.get(IssueCache, (space_id, str(issue_id).lower()), populate_existing=True)
    if row is None:
        return False
    description = _text(data, "description_stripped") or html_to_text(
        _text(data, "description_html")
    )
    return await ensure_mirrored_work_item(
        db,
        space_id,
        project,
        row,
        description=description[:DESCRIPTION_MAX],
        created_at=_parse_created(data),
    )


async def cancel_mirrored(
    db: AsyncSession, space_id: uuid.UUID, plane_issue_ids: Collection[str]
) -> int:
    """Plane issues were deleted: soft-remove their Plane-originated items (state cancelled)."""
    if not plane_issue_ids:
        return 0
    result = await db.execute(
        update(WorkItem)
        .where(
            and_(
                WorkItem.space_id == space_id,
                WorkItem.origin == ORIGIN_PLANE,
                WorkItem.plane_issue_id.in_({x.lower() for x in plane_issue_ids}),
                WorkItem.local_state_group != "cancelled",
            )
        )
        .values(
            local_state_group="cancelled", sync_state=SyncState.local_only, updated_at=func.now()
        )
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]
