"""Progress dashboards, events feed and weekly-digest data (read-only, DB only)."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from sqlalchemy import select

from app.api.deps import DB
from app.api.errors import ApiError
from app.api.pagination import Pagination, paginate
from app.auth.deps import CurrentUser
from app.models import Event, Project, SpaceRole
from app.progress import service
from app.progress.schemas import Digest, EventOut, EventPage, ProjectProgress, SpaceProgress
from app.tenancy import project_access_for, space_access_for, visible_projects_clause

router = APIRouter()


async def _visible_projects(db: DB, user: CurrentUser, space_id: uuid.UUID) -> list[Project]:
    stmt = (
        select(Project)
        .where(Project.space_id == space_id, visible_projects_clause(user))
        .order_by(Project.created_at, Project.id)
    )
    return list(await db.scalars(stmt))


@router.get(
    "/projects/{project_id}/progress",
    operation_id="getProjectProgress",
    tags=["progress"],
    response_model_exclude_none=True,
)
async def get_project_progress(project_id: uuid.UUID, user: CurrentUser, db: DB) -> ProjectProgress:
    access = await project_access_for(db, user, project_id)  # viewer allowed
    return await service.project_progress(db, access.project)


@router.get(
    "/spaces/{space_id}/progress",
    operation_id="getSpaceProgress",
    tags=["progress"],
    response_model_exclude_none=True,
)
async def get_space_progress(space_id: uuid.UUID, user: CurrentUser, db: DB) -> SpaceProgress:
    access = await space_access_for(db, user, space_id)  # viewer allowed
    projects = await _visible_projects(db, user, access.space.id)
    return await service.space_progress(db, access.space.id, projects)


@router.get(
    "/spaces/{space_id}/events",
    operation_id="listEvents",
    tags=["events"],
)
async def list_events(
    space_id: uuid.UUID,
    user: CurrentUser,
    db: DB,
    page: Pagination,
    source: Annotated[
        Literal["plane_webhook", "reconcile", "mcp", "system", "stt"] | None, Query()
    ] = None,
) -> EventPage:
    # Viewers see the progress page only (epic plan, section 3): members and admins get the feed.
    access = await space_access_for(db, user, space_id, SpaceRole.member)
    stmt = select(Event).where(Event.space_id == access.space.id)
    if source is not None:
        stmt = stmt.where(Event.source == source)
    stmt = stmt.order_by(Event.created_at.desc(), Event.id.desc())
    data = await paginate(
        db,
        stmt,
        page,
        lambda r: EventOut(
            id=r[0].id,
            source=r[0].source,
            type=r[0].type,
            summary=r[0].summary,
            payload=r[0].payload,
            created_at=r[0].created_at,
        ),
    )
    return EventPage(**data)


@router.get(
    "/spaces/{space_id}/digest",
    operation_id="getDigest",
    tags=["digest"],
    response_model_exclude_none=True,
)
async def get_digest(
    space_id: uuid.UUID,
    user: CurrentUser,
    db: DB,
    week_of: Annotated[
        date | None, Query(description="Monday of the week; defaults to the last complete week.")
    ] = None,
) -> Digest:
    # Digest content includes work-item titles beyond the progress page: members and admins only.
    access = await space_access_for(db, user, space_id, SpaceRole.member)
    if week_of is not None and week_of.weekday() != 0:
        raise ApiError(400, "validation_error", "week_of must be a Monday")
    projects = await _visible_projects(db, user, access.space.id)
    return await service.digest(
        db, access.space.id, projects, week_of, superadmin=user.is_superadmin
    )
