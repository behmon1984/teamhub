"""Progress, digest numbers: computed from ``issue_cache`` + ``work_items`` only.

No Plane calls happen here (or anywhere on the request path). Issues that exist only in Plane
count in every number, but the item *lists* need a TeamHub ``work_item_id`` (required by the
spec, and we never invent one), so they only list issues linked to a TeamHub work item.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CycleCache, IssueCache, Project, UserPlaneMap, WorkItem
from app.plane_sync.service import effective_assignee, sync_health
from app.progress.schemas import (
    CycleProgress,
    Digest,
    DigestProject,
    KpiCounts,
    ProgressItem,
    ProjectProgress,
    SpaceProgress,
    WorkItemRef,
)
from app.schemas.plane import SyncHealth
from app.schemas.tenancy import ProjectOut

TEHRAN = ZoneInfo("Asia/Tehran")
RECENT_WINDOW = timedelta(days=14)
LIST_LIMIT = 20
DIGEST_LIST_LIMIT = 100
_CLOSED = ("completed", "cancelled")

_PREFIX = re.compile(
    r"""^\s*(?:
        \[[^\]]{1,24}\]                      # [BE] / [Mobile+BE]
      | (?:fix|feat|feature|bug|bugfix|hotfix|chore|refactor|docs|perf|test|task)
        (?:\([^)]{0,24}\))?!?\s*:          # fix: / feat(api):
    )\s*""",
    re.IGNORECASE | re.VERBOSE,
)


def utcnow() -> datetime:
    return datetime.now(UTC)


def week_start(at: datetime) -> datetime:
    """Monday 00:00 Asia/Tehran of the week containing ``at``, as an aware UTC datetime."""
    local = at.astimezone(TEHRAN)
    monday = (local - timedelta(days=local.weekday())).date()
    return datetime(monday.year, monday.month, monday.day, tzinfo=TEHRAN).astimezone(UTC)


def week_bounds(monday: date) -> tuple[datetime, datetime]:
    start = datetime(monday.year, monday.month, monday.day, tzinfo=TEHRAN)
    return start.astimezone(UTC), (start + timedelta(days=7)).astimezone(UTC)


def last_complete_week(at: datetime) -> date:
    return week_start(at).astimezone(TEHRAN).date() - timedelta(days=7)


def plain_summary(title: str) -> str:
    """Deterministic plain-language line: technical prefixes ("[BE]", "fix:") removed."""
    text = title
    for _ in range(5):
        stripped = _PREFIX.sub("", text, count=1)
        if stripped == text:
            break
        text = stripped
    text = " ".join(text.split())
    if not text:
        text = " ".join(title.split())
    return text[:1].upper() + text[1:]


def _has_label(row: IssueCache, name: str) -> bool:
    return any(x.lower() == name for x in row.label_names)


@dataclass
class _Row:
    issue: IssueCache
    work_item_id: uuid.UUID | None
    work_item_created_at: datetime | None
    assignee: uuid.UUID | None

    @property
    def group(self) -> str:
        return self.issue.state_group or "backlog"

    @property
    def is_open(self) -> bool:
        return self.group not in _CLOSED


async def _load_rows(
    db: AsyncSession, space_id: uuid.UUID, project_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[_Row]]:
    out: dict[uuid.UUID, list[_Row]] = {pid: [] for pid in project_ids}
    if not project_ids:
        return out
    pmap = {
        r.user_id: r.plane_member_id
        for r in await db.scalars(select(UserPlaneMap).where(UserPlaneMap.space_id == space_id))
    }
    stmt = (
        select(IssueCache, WorkItem.id, WorkItem.assignee_id, WorkItem.created_at)
        .outerjoin(
            WorkItem,
            and_(
                WorkItem.space_id == IssueCache.space_id,
                WorkItem.plane_issue_id == IssueCache.plane_issue_id,
            ),
        )
        .where(IssueCache.space_id == space_id, IssueCache.project_id.in_(project_ids))
    )
    for issue, wi_id, wi_assignee, wi_created in (await db.execute(stmt)).all():
        eff = effective_assignee(
            wi_assignee, pmap, plane_assignee_ids=list(issue.plane_assignee_ids)
        )
        out[issue.project_id].append(_Row(issue, wi_id, wi_created, eff.user_id))
    return out


def _percent(done: int, total: int) -> float:
    return round(done * 100 / total, 1) if total else 0.0


def _kpis(
    rows: list[_Row], today: date, week_from: datetime, week_to: datetime | None
) -> KpiCounts:
    k = KpiCounts()
    for r in rows:
        i = r.issue
        if r.is_open:
            if _has_label(i, "bug"):
                k.open_bugs += 1
            else:
                k.open_tasks += 1
            if i.due_date is not None and i.due_date < today:
                k.overdue += 1
            if r.assignee is None:
                k.unassigned += 1
        elif (
            r.group == "completed"
            and i.completed_at is not None
            and i.completed_at >= week_from
            and (week_to is None or i.completed_at < week_to)
        ):
            k.done_this_week += 1
    return k


def _items(rows: list[_Row], label: str, since: datetime) -> list[ProgressItem]:
    hits = [
        r
        for r in rows
        if r.group == "completed"
        and r.work_item_id is not None
        and r.issue.completed_at is not None
        and r.issue.completed_at >= since
        and _has_label(r.issue, label)
    ]
    hits.sort(key=lambda r: (r.issue.completed_at, r.issue.plane_issue_id), reverse=True)
    return [_progress_item(r) for r in hits[:LIST_LIMIT]]


def _progress_item(r: _Row) -> ProgressItem:
    if r.work_item_id is None:
        raise ValueError("progress items need a linked work item")
    return ProgressItem(
        work_item_id=r.work_item_id,
        title=r.issue.name,
        completed_at=r.issue.completed_at,
        plain_summary=plain_summary(r.issue.name),
    )


async def _current_cycle(
    db: AsyncSession, space_id: uuid.UUID, project_id: uuid.UUID, rows: list[_Row], today: date
) -> CycleProgress | None:
    cycle = await db.scalar(
        select(CycleCache)
        .where(
            CycleCache.space_id == space_id,
            CycleCache.project_id == project_id,
            CycleCache.start_date <= today,
            CycleCache.end_date >= today,
        )
        .order_by(CycleCache.start_date.desc(), CycleCache.plane_cycle_id)
        .limit(1)
    )
    if cycle is None:
        return None
    members = [
        r for r in rows if r.issue.cycle_id == cycle.plane_cycle_id and r.group != "cancelled"
    ]
    done = sum(1 for r in members if r.group == "completed")
    return CycleProgress(
        name=cycle.name,
        start_date=cycle.start_date,
        end_date=cycle.end_date,
        done=done,
        total=len(members),
        percent=_percent(done, len(members)),
    )


async def _project_progress(
    db: AsyncSession, project: Project, rows: list[_Row], at: datetime, sync: SyncHealth
) -> ProjectProgress:
    counted = [r for r in rows if r.group != "cancelled"]
    done = sum(1 for r in counted if r.group == "completed")
    today = at.astimezone(TEHRAN).date()
    return ProjectProgress(
        project_id=project.id,
        done=done,
        total=len(counted),
        percent=_percent(done, len(counted)),
        new_features=_items(rows, "feature", at - RECENT_WINDOW),
        fixed_bugs=_items(rows, "bug", at - RECENT_WINDOW),
        current_cycle=await _current_cycle(db, project.space_id, project.id, rows, today),
        kpis=_kpis(rows, today, week_start(at), None),
        sync=sync,
        generated_at=at,
    )


async def project_progress(db: AsyncSession, project: Project) -> ProjectProgress:
    at = utcnow()
    rows = (await _load_rows(db, project.space_id, [project.id]))[project.id]
    return await _project_progress(db, project, rows, at, await sync_health(db, project.space_id))


async def space_progress(
    db: AsyncSession, space_id: uuid.UUID, projects: list[Project]
) -> SpaceProgress:
    at = utcnow()
    rows = await _load_rows(db, space_id, [p.id for p in projects])
    sync = await sync_health(db, space_id)
    out = [await _project_progress(db, p, rows[p.id], at, sync) for p in projects]
    total = KpiCounts()
    for p in out:
        total = total.add(p.kpis)
    return SpaceProgress(space_id=space_id, projects=out, kpis=total, sync=sync, generated_at=at)


def _ref(r: _Row) -> WorkItemRef:
    if r.work_item_id is None:
        raise ValueError("work item refs need a linked work item")
    group = (
        r.group
        if r.group in ("backlog", "unstarted", "started", "completed", "cancelled")
        else "backlog"
    )
    return WorkItemRef(id=r.work_item_id, title=r.issue.name, state_group=group)


async def digest(
    db: AsyncSession,
    space_id: uuid.UUID,
    projects: list[Project],
    monday: date | None,
    *,
    superadmin: bool,
) -> Digest:
    at = utcnow()
    monday = monday or last_complete_week(at)
    start, end = week_bounds(monday)
    rows = await _load_rows(db, space_id, [p.id for p in projects])
    sync = await sync_health(db, space_id)
    today = at.astimezone(TEHRAN).date()
    entries: list[DigestProject] = []
    total = KpiCounts()
    for p in projects:
        prow = rows[p.id]
        progress = await _project_progress(db, p, prow, at, sync)
        completed = [
            r
            for r in prow
            if r.group == "completed"
            and r.work_item_id is not None
            and r.issue.completed_at is not None
            and start <= r.issue.completed_at < end
        ]
        completed.sort(key=lambda r: (r.issue.completed_at, r.issue.plane_issue_id), reverse=True)
        opened = [
            r
            for r in prow
            if r.work_item_id is not None
            and r.work_item_created_at is not None
            and start <= r.work_item_created_at < end
        ]
        opened.sort(key=lambda r: (r.work_item_created_at, str(r.work_item_id)), reverse=True)
        overdue = [
            r
            for r in prow
            if r.is_open
            and r.work_item_id is not None
            and r.issue.due_date is not None
            and r.issue.due_date < today
        ]
        overdue.sort(key=lambda r: (r.issue.due_date, str(r.work_item_id)))
        kp = _kpis(prow, today, start, end)
        progress.kpis = kp  # done_this_week of the digest week, not the current one
        total = total.add(kp)
        entries.append(
            DigestProject(
                project=ProjectOut(
                    id=p.id,
                    space_id=p.space_id,
                    name=p.name,
                    description=p.description,
                    hidden=p.hidden,
                    created_at=p.created_at,
                    plane_project_id=p.plane_project_id if superadmin else None,
                ),
                progress=progress,
                completed=[_progress_item(r) for r in completed[:DIGEST_LIST_LIMIT]],
                opened=[_ref(r) for r in opened[:DIGEST_LIST_LIMIT]],
                overdue=[_ref(r) for r in overdue[:DIGEST_LIST_LIMIT]],
            )
        )
    return Digest(space_id=space_id, week_of=monday, projects=entries, kpis=total, generated_at=at)
