"""Seeding helpers: write issue_cache / work_items rows directly (progress reads only those)."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

from plane_world import PlaneWorld

from app.models import (
    CycleCache,
    IssueCache,
    SyncState,
    WorkItem,
    WorkItemKind,
    WorkPriority,
)

# Wednesday 2026-11-18 10:00 UTC. Tehran is UTC+03:30 all year, so this week's Monday 00:00
# Tehran is Sunday 2026-11-15 20:30 UTC.
NOW = datetime(2026, 11, 18, 10, 0, tzinfo=UTC)
WEEK_START = datetime(2026, 11, 15, 20, 30, tzinfo=UTC)


async def seed_issue(
    pw: PlaneWorld,
    project_id: str,
    name: str,
    *,
    group: str = "unstarted",
    labels: tuple[str, ...] = (),
    completed_at: datetime | None = None,
    due: date | None = None,
    linked: bool = True,
    assignee: str | None = None,  # TeamHub user id owning the work item
    plane_assignees: tuple[str, ...] = (),
    cycle_id: str | None = None,
    space_id: str | None = None,
    created_at: datetime | None = None,
) -> uuid.UUID | None:
    """Insert a cache row (and, when ``linked``, its TeamHub work item). Returns the item id."""
    space = uuid.UUID(space_id or pw.world.space_a)
    issue_id = str(uuid.uuid4())
    item_id: uuid.UUID | None = None
    async with pw.sessionmaker() as db:
        db.add(
            IssueCache(
                space_id=space,
                plane_issue_id=issue_id,
                project_id=uuid.UUID(project_id),
                name=name,
                state_group=group,
                state_name=group.title(),
                label_names=list(labels),
                plane_assignee_ids=list(plane_assignees),
                due_date=due,
                completed_at=completed_at,
                cycle_id=cycle_id,
            )
        )
        if linked:
            item_id = uuid.uuid4()
            wi: dict[str, Any] = {}
            if created_at is not None:
                wi["created_at"] = created_at
            db.add(
                WorkItem(
                    id=item_id,
                    space_id=space,
                    project_id=uuid.UUID(project_id),
                    kind=WorkItemKind.bug if "Bug" in labels else WorkItemKind.task,
                    title=name,
                    priority=WorkPriority.medium,
                    assignee_id=uuid.UUID(assignee) if assignee else None,
                    plane_issue_id=issue_id,
                    created_by=uuid.UUID(pw.world.user_ids["09121000001"]),
                    sync_state=SyncState.synced,
                    **wi,
                )
            )
        await db.commit()
    return item_id


async def seed_cycle(
    pw: PlaneWorld, project_id: str, cycle_id: str, name: str, start: date, end: date
) -> None:
    async with pw.sessionmaker() as db:
        db.add(
            CycleCache(
                space_id=uuid.UUID(pw.world.space_a),
                plane_cycle_id=cycle_id,
                project_id=uuid.UUID(project_id),
                name=name,
                start_date=start,
                end_date=end,
            )
        )
        await db.commit()
