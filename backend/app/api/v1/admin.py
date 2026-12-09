"""Superadmin routes for spaces, projects, members and invitations (tag ``admin``).

Plane link/member/invite operations live in ``admin_plane.py``.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Response
from sqlalchemy import func, select

from app.api.deps import DB
from app.api.pagination import Pagination, paginate
from app.api.v1.spaces import member_out, project_out
from app.auth.deps import Superadmin, require_superadmin
from app.messaging import service as messaging_service
from app.models import Invitation, PlaneLink, Project, Space, SpaceMember, User
from app.plane_sync.service import is_linked
from app.schemas.tenancy import (
    AdminSpaceOut,
    InvitationCreate,
    InvitationOut,
    MemberOut,
    MemberRoleChange,
    Page,
    ProjectCreate,
    ProjectOut,
    ProjectUpdate,
    SpaceCreate,
    SpaceUpdate,
)
from app.tenancy import NotFound, service

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_superadmin)])


def _admin_space_out(
    space: Space, members: int, projects: int, plane_linked: bool = False
) -> AdminSpaceOut:
    return AdminSpaceOut(
        id=space.id,
        name=space.name,
        created_at=space.created_at,
        member_count=members,
        project_count=projects,
        plane_linked=plane_linked,
    )


# ---- spaces ---------------------------------------------------------------------------


@router.get("/spaces", operation_id="adminListSpaces")
async def admin_list_spaces(db: DB, page: Pagination) -> Page[AdminSpaceOut]:
    members = (
        select(func.count())
        .select_from(SpaceMember)
        .where(SpaceMember.space_id == Space.id)
        .scalar_subquery()
    )
    projects = (
        select(func.count())
        .select_from(Project)
        .where(Project.space_id == Space.id, Project.deleted_at.is_(None))
        .scalar_subquery()
    )
    linked = (
        select(func.count())
        .select_from(PlaneLink)
        .where(PlaneLink.space_id == Space.id)
        .scalar_subquery()
    )
    stmt = (
        select(Space, members, projects, linked)
        .where(Space.deleted_at.is_(None))
        .order_by(Space.created_at, Space.id)
    )
    data = await paginate(db, stmt, page, lambda r: _admin_space_out(r[0], r[1], r[2], r[3] > 0))
    return Page[AdminSpaceOut](**data)


@router.post("/spaces", operation_id="adminCreateSpace", status_code=201)
async def admin_create_space(body: SpaceCreate, db: DB) -> AdminSpaceOut:
    space = Space(name=body.name, slug=await service.unique_space_slug(db, body.name))
    db.add(space)
    await db.flush()
    messaging_service.add_general_channel(db, space)
    await db.commit()
    await db.refresh(space)
    return _admin_space_out(space, 0, 0)


@router.get("/spaces/{space_id}", operation_id="adminGetSpace")
async def admin_get_space(space_id: uuid.UUID, db: DB) -> AdminSpaceOut:
    space = await service.admin_space(db, space_id)
    return _admin_space_out(
        space, *await service.space_counts(db, space.id), await is_linked(db, space.id)
    )


@router.patch("/spaces/{space_id}", operation_id="adminUpdateSpace")
async def admin_update_space(space_id: uuid.UUID, body: SpaceUpdate, db: DB) -> AdminSpaceOut:
    space = await service.admin_space(db, space_id)
    if body.name is not None:
        space.name = body.name
    await db.commit()
    await db.refresh(space)
    return _admin_space_out(
        space, *await service.space_counts(db, space.id), await is_linked(db, space.id)
    )


@router.delete("/spaces/{space_id}", operation_id="adminDeleteSpace", status_code=204)
async def admin_delete_space(space_id: uuid.UUID, db: DB) -> Response:
    await service.delete_space(db, await service.admin_space(db, space_id))
    return Response(status_code=204)


# ---- projects -------------------------------------------------------------------------


@router.get(
    "/spaces/{space_id}/projects",
    operation_id="adminListProjects",
    response_model_exclude_none=True,
)
async def admin_list_projects(space_id: uuid.UUID, db: DB, page: Pagination) -> Page[ProjectOut]:
    space = await service.admin_space(db, space_id)
    stmt = (
        select(Project)
        .where(Project.space_id == space.id, Project.deleted_at.is_(None))
        .order_by(Project.created_at, Project.id)
    )
    data = await paginate(db, stmt, page, lambda r: project_out(r[0], superadmin=True))
    return Page[ProjectOut](**data)


@router.post(
    "/spaces/{space_id}/projects",
    operation_id="adminCreateProject",
    status_code=201,
    response_model_exclude_none=True,
)
async def admin_create_project(space_id: uuid.UUID, body: ProjectCreate, db: DB) -> ProjectOut:
    space = await service.admin_space(db, space_id)
    project = Project(
        space_id=space.id,
        name=body.name,
        slug=await service.unique_project_slug(db, space.id, body.name),
        description=body.description,
        hidden=body.hidden,
        plane_project_id=body.plane_project_id,
    )
    db.add(project)
    await db.flush()
    messaging_service.add_project_channel(db, project)
    await service.set_project_members(db, project, body.member_ids or [])
    await db.commit()
    await db.refresh(project)
    return project_out(project, superadmin=True)


@router.get(
    "/projects/{project_id}", operation_id="adminGetProject", response_model_exclude_none=True
)
async def admin_get_project(project_id: uuid.UUID, db: DB) -> ProjectOut:
    return project_out(await service.admin_project(db, project_id), superadmin=True)


@router.patch(
    "/projects/{project_id}", operation_id="adminUpdateProject", response_model_exclude_none=True
)
async def admin_update_project(project_id: uuid.UUID, body: ProjectUpdate, db: DB) -> ProjectOut:
    project = await service.admin_project(db, project_id)
    sent = body.model_fields_set
    if body.name is not None:
        project.name = body.name
    if "description" in sent:
        project.description = body.description
    if body.hidden is not None:
        project.hidden = body.hidden
    if "plane_project_id" in sent:
        project.plane_project_id = body.plane_project_id
    if body.member_ids is not None:
        await service.set_project_members(db, project, body.member_ids)
    await db.commit()
    await db.refresh(project)
    return project_out(project, superadmin=True)


@router.delete("/projects/{project_id}", operation_id="adminDeleteProject", status_code=204)
async def admin_delete_project(project_id: uuid.UUID, db: DB) -> Response:
    await service.delete_project(db, await service.admin_project(db, project_id))
    return Response(status_code=204)


# ---- invitations ----------------------------------------------------------------------


@router.get("/spaces/{space_id}/invitations", operation_id="adminListInvitations")
async def admin_list_invitations(
    space_id: uuid.UUID, db: DB, page: Pagination
) -> Page[InvitationOut]:
    space = await service.admin_space(db, space_id)
    stmt = (
        select(Invitation)
        .where(Invitation.space_id == space.id)
        .order_by(Invitation.created_at.desc(), Invitation.id)
    )
    data = await paginate(db, stmt, page, lambda r: service.invitation_out(r[0]))
    return Page[InvitationOut](**data)


@router.post(
    "/spaces/{space_id}/invitations", operation_id="adminCreateInvitation", status_code=201
)
async def admin_create_invitation(
    space_id: uuid.UUID, body: InvitationCreate, admin: Superadmin, db: DB
) -> InvitationOut:
    space = await service.admin_space(db, space_id)
    inv = await service.create_invitation(
        db,
        space,
        admin,
        identifier=body.identifier,
        role=body.role,
        name=body.name,
        project_ids=body.project_ids or [],
    )
    return service.invitation_out(inv)


@router.delete(
    "/invitations/{invitation_id}", operation_id="adminRevokeInvitation", status_code=204
)
async def admin_revoke_invitation(invitation_id: uuid.UUID, db: DB) -> Response:
    await service.revoke_invitation(db, invitation_id)
    return Response(status_code=204)


# ---- members --------------------------------------------------------------------------


@router.get("/spaces/{space_id}/members", operation_id="adminListMembers")
async def admin_list_members(space_id: uuid.UUID, db: DB, page: Pagination) -> Page[MemberOut]:
    space = await service.admin_space(db, space_id)
    stmt = (
        select(SpaceMember, User)
        .join(User, User.id == SpaceMember.user_id)
        .where(SpaceMember.space_id == space.id)
        .order_by(SpaceMember.created_at, SpaceMember.user_id)
    )
    data = await paginate(
        db, stmt, page, lambda r: member_out(r[0], r[1], with_phone=True, with_email=True)
    )
    return Page[MemberOut](**data)


@router.patch("/spaces/{space_id}/members/{user_id}", operation_id="adminChangeMemberRole")
async def admin_change_member_role(
    space_id: uuid.UUID, user_id: uuid.UUID, body: MemberRoleChange, db: DB
) -> MemberOut:
    space = await service.admin_space(db, space_id)
    membership = await service.get_membership(db, space.id, user_id)
    membership.role = body.role
    await db.commit()
    await db.refresh(membership)
    user = await db.get(User, user_id)
    if user is None:  # unreachable: membership FK guarantees the user row
        raise NotFound()
    return member_out(membership, user, with_phone=True, with_email=True)


@router.delete(
    "/spaces/{space_id}/members/{user_id}", operation_id="adminRemoveMember", status_code=204
)
async def admin_remove_member(space_id: uuid.UUID, user_id: uuid.UUID, db: DB) -> Response:
    space = await service.admin_space(db, space_id)
    await service.remove_member(db, space.id, user_id)
    return Response(status_code=204)
