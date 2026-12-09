"""Scoped access layer: the ONLY way routes load space/project data for a caller.

Membership is resolved inside the query itself (no "fetch then check"), so a row the caller
may not see is indistinguishable from a row that does not exist: both raise ``NotFound``.
``Forbidden`` is raised only for a caller who *can* see the row but lacks the role.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ApiError
from app.models import ROLE_RANK, Project, ProjectMember, Space, SpaceMember, SpaceRole, User


def NotFound() -> ApiError:  # noqa: N802 - reads like an exception class at call sites
    # Same body as the framework's unknown-route 404 so nothing distinguishes the two.
    return ApiError(404, "not_found", "Not Found")


def Forbidden() -> ApiError:  # noqa: N802
    return ApiError(403, "forbidden_role", "your role does not allow this action")


@dataclass(frozen=True)
class SpaceAccess:
    space: Space
    role: SpaceRole
    is_superadmin: bool

    @property
    def sees_phones(self) -> bool:
        return self.is_superadmin or self.role is SpaceRole.admin


@dataclass(frozen=True)
class ProjectAccess:
    project: Project
    space_role: SpaceRole
    is_superadmin: bool


def _check_role(role: SpaceRole, min_role: SpaceRole | None) -> None:
    if min_role is not None and ROLE_RANK[role] < ROLE_RANK[min_role]:
        raise Forbidden()


def visible_projects_clause(user: User):  # type: ignore[no-untyped-def]
    """SQL predicate: projects (already joined on a space the user belongs to) the user sees."""
    if user.is_superadmin:
        return Project.deleted_at.is_(None)
    member_of_project = exists().where(
        ProjectMember.project_id == Project.id, ProjectMember.user_id == user.id
    )
    return (Project.deleted_at.is_(None)) & or_(Project.hidden.is_(False), member_of_project)


async def space_access_for(
    db: AsyncSession, user: User, space_id: uuid.UUID, min_role: SpaceRole | None = None
) -> SpaceAccess:
    stmt = select(Space, SpaceMember.role).outerjoin(
        SpaceMember, (SpaceMember.space_id == Space.id) & (SpaceMember.user_id == user.id)
    )
    stmt = stmt.where(Space.id == space_id, Space.deleted_at.is_(None))
    if not user.is_superadmin:
        stmt = stmt.where(SpaceMember.user_id.is_not(None))
    row = (await db.execute(stmt)).first()
    if row is None:
        raise NotFound()
    role: SpaceRole = row[1] if row[1] is not None else SpaceRole.admin
    if not user.is_superadmin:
        _check_role(role, min_role)
    return SpaceAccess(space=row[0], role=role, is_superadmin=user.is_superadmin)


async def get_space_for(
    db: AsyncSession, user: User, space_id: uuid.UUID, min_role: SpaceRole | None = None
) -> Space:
    return (await space_access_for(db, user, space_id, min_role)).space


async def project_access_for(
    db: AsyncSession, user: User, project_id: uuid.UUID, min_role: SpaceRole | None = None
) -> ProjectAccess:
    stmt = (
        select(Project, SpaceMember.role)
        .join(Space, Space.id == Project.space_id)
        .outerjoin(
            SpaceMember, (SpaceMember.space_id == Space.id) & (SpaceMember.user_id == user.id)
        )
        .where(Project.id == project_id, Space.deleted_at.is_(None))
        .where(visible_projects_clause(user))
    )
    if not user.is_superadmin:
        stmt = stmt.where(SpaceMember.user_id.is_not(None))
    row = (await db.execute(stmt)).first()
    if row is None:
        raise NotFound()
    role: SpaceRole = row[1] if row[1] is not None else SpaceRole.admin
    if not user.is_superadmin:
        _check_role(role, min_role)
    return ProjectAccess(project=row[0], space_role=role, is_superadmin=user.is_superadmin)


async def get_project_for(
    db: AsyncSession, user: User, project_id: uuid.UUID, min_role: SpaceRole | None = None
) -> Project:
    return (await project_access_for(db, user, project_id, min_role)).project
