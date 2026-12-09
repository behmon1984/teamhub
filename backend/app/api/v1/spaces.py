"""Member-facing space and project routes. All data loads go through ``app.tenancy``."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter
from sqlalchemy import select

from app.api.deps import DB
from app.api.pagination import Pagination, paginate
from app.auth.deps import CurrentUser
from app.models import Project, ProjectMember, Space, SpaceMember, User
from app.schemas.tenancy import MemberOut, Page, ProjectOut, SpaceOut
from app.tenancy import (
    project_access_for,
    space_access_for,
    visible_projects_clause,
)

router = APIRouter(tags=["spaces"])


def project_out(project: Project, *, superadmin: bool) -> ProjectOut:
    return ProjectOut(
        id=project.id,
        space_id=project.space_id,
        name=project.name,
        description=project.description,
        hidden=project.hidden,
        created_at=project.created_at,
        plane_project_id=project.plane_project_id if superadmin else None,
    )


def member_out(
    m: SpaceMember, user: User, *, with_phone: bool, with_email: bool = False
) -> MemberOut:
    return MemberOut(
        user_id=user.id,
        name=user.name,
        role=m.role,
        joined_at=m.created_at,
        phone=user.phone if with_phone else None,
        email=user.email if with_email else None,
    )


@router.get("/spaces", operation_id="listSpaces", response_model_exclude_none=True)
async def list_spaces(user: CurrentUser, db: DB, page: Pagination) -> Page[SpaceOut]:
    stmt = (
        select(Space, SpaceMember.role)
        .join(SpaceMember, SpaceMember.space_id == Space.id)
        .where(SpaceMember.user_id == user.id, Space.deleted_at.is_(None))
        .order_by(Space.created_at, Space.id)
    )
    data = await paginate(
        db,
        stmt,
        page,
        lambda r: SpaceOut(id=r[0].id, name=r[0].name, created_at=r[0].created_at, my_role=r[1]),
    )
    return Page[SpaceOut](**data)


@router.get("/spaces/{space_id}", operation_id="getSpace")
async def get_space(space_id: uuid.UUID, user: CurrentUser, db: DB) -> SpaceOut:
    access = await space_access_for(db, user, space_id)
    s = access.space
    return SpaceOut(id=s.id, name=s.name, created_at=s.created_at, my_role=access.role)


@router.get(
    "/spaces/{space_id}/members", operation_id="listSpaceMembers", response_model_exclude_none=True
)
async def list_space_members(
    space_id: uuid.UUID, user: CurrentUser, db: DB, page: Pagination
) -> Page[MemberOut]:
    access = await space_access_for(db, user, space_id)
    stmt = (
        select(SpaceMember, User)
        .join(User, User.id == SpaceMember.user_id)
        .where(SpaceMember.space_id == access.space.id)
        .order_by(SpaceMember.created_at, SpaceMember.user_id)
    )
    data = await paginate(
        db, stmt, page, lambda r: member_out(r[0], r[1], with_phone=access.sees_phones)
    )
    return Page[MemberOut](**data)


@router.get(
    "/spaces/{space_id}/projects",
    operation_id="listSpaceProjects",
    response_model_exclude_none=True,
)
async def list_space_projects(
    space_id: uuid.UUID, user: CurrentUser, db: DB, page: Pagination
) -> Page[ProjectOut]:
    access = await space_access_for(db, user, space_id)
    stmt = (
        select(Project)
        .where(Project.space_id == access.space.id, visible_projects_clause(user))
        .order_by(Project.created_at, Project.id)
    )
    data = await paginate(
        db, stmt, page, lambda r: project_out(r[0], superadmin=user.is_superadmin)
    )
    return Page[ProjectOut](**data)


@router.get("/projects/{project_id}", operation_id="getProject", response_model_exclude_none=True)
async def get_project(project_id: uuid.UUID, user: CurrentUser, db: DB) -> ProjectOut:
    access = await project_access_for(db, user, project_id)
    return project_out(access.project, superadmin=user.is_superadmin)


@router.get(
    "/projects/{project_id}/members",
    operation_id="listProjectMembers",
    response_model_exclude_none=True,
)
async def list_project_members(
    project_id: uuid.UUID, user: CurrentUser, db: DB, page: Pagination
) -> Page[MemberOut]:
    access = await project_access_for(db, user, project_id)
    project = access.project
    with_phone = access.is_superadmin or access.space_role.value == "admin"
    stmt: Any = (
        select(SpaceMember, User)
        .join(User, User.id == SpaceMember.user_id)
        .where(SpaceMember.space_id == project.space_id)
        .order_by(SpaceMember.created_at, SpaceMember.user_id)
    )
    if project.hidden:
        # Hidden project: only explicitly added members (always a subset of space members).
        stmt = stmt.join(
            ProjectMember,
            (ProjectMember.user_id == SpaceMember.user_id)
            & (ProjectMember.project_id == project.id),
        )
    data = await paginate(db, stmt, page, lambda r: member_out(r[0], r[1], with_phone=with_phone))
    return Page[MemberOut](**data)
