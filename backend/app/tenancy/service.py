"""Superadmin operations on spaces, projects, members and invitations.

Callers (routes) have already passed ``require_superadmin``. Everything here is still
filtered for soft-deleted rows so a deleted space/project is a 404 for admins too.
"""

from __future__ import annotations

import re
import secrets
import uuid
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ApiError
from app.auth.identifier import Identifier
from app.models import (
    AuthSession,
    Invitation,
    Project,
    ProjectMember,
    Space,
    SpaceMember,
    SpaceRole,
    User,
)
from app.schemas.tenancy import InvitationOut
from app.tenancy.access import NotFound


def _now() -> datetime:
    return datetime.now(UTC)


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60]
    return slug or "item"


async def unique_space_slug(db: AsyncSession, name: str) -> str:
    base = slugify(name)
    slug = base
    while await db.scalar(select(Space.id).where(Space.slug == slug)) is not None:
        slug = f"{base}-{secrets.token_hex(3)}"
    return slug


async def unique_project_slug(db: AsyncSession, space_id: uuid.UUID, name: str) -> str:
    base = slugify(name)
    slug = base
    while (
        await db.scalar(
            select(Project.id).where(Project.space_id == space_id, Project.slug == slug)
        )
        is not None
    ):
        slug = f"{base}-{secrets.token_hex(3)}"
    return slug


def validation_error(detail: str) -> ApiError:
    return ApiError(422, "validation_error", detail)


# ---- spaces ---------------------------------------------------------------------------


async def admin_space(db: AsyncSession, space_id: uuid.UUID) -> Space:
    space = await db.scalar(select(Space).where(Space.id == space_id, Space.deleted_at.is_(None)))
    if space is None:
        raise NotFound()
    return space


async def space_counts(db: AsyncSession, space_id: uuid.UUID) -> tuple[int, int]:
    members = await db.scalar(
        select(func.count()).select_from(SpaceMember).where(SpaceMember.space_id == space_id)
    )
    projects = await db.scalar(
        select(func.count())
        .select_from(Project)
        .where(Project.space_id == space_id, Project.deleted_at.is_(None))
    )
    return members or 0, projects or 0


async def delete_space(db: AsyncSession, space: Space) -> None:
    if (await space_counts(db, space.id))[1] > 0:
        raise ApiError(409, "conflict", "space still has projects; delete them first")
    space.deleted_at = _now()
    await db.commit()


# ---- members --------------------------------------------------------------------------


async def space_member_ids(db: AsyncSession, space_id: uuid.UUID) -> set[uuid.UUID]:
    rows = await db.scalars(select(SpaceMember.user_id).where(SpaceMember.space_id == space_id))
    return set(rows)


async def get_membership(db: AsyncSession, space_id: uuid.UUID, user_id: uuid.UUID) -> SpaceMember:
    row = await db.scalar(
        select(SpaceMember).where(SpaceMember.space_id == space_id, SpaceMember.user_id == user_id)
    )
    if row is None:
        raise NotFound()
    return row


async def _delete_project_memberships(
    db: AsyncSession, space_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    project_ids = select(Project.id).where(Project.space_id == space_id)
    await db.execute(
        delete(ProjectMember).where(
            ProjectMember.user_id == user_id, ProjectMember.project_id.in_(project_ids)
        )
    )


async def remove_member(db: AsyncSession, space_id: uuid.UUID, user_id: uuid.UUID) -> None:
    membership = await get_membership(db, space_id, user_id)
    await _delete_project_memberships(db, space_id, user_id)
    await db.delete(membership)
    await db.commit()


# ---- projects -------------------------------------------------------------------------


async def admin_project(db: AsyncSession, project_id: uuid.UUID) -> Project:
    project = await db.scalar(
        select(Project)
        .join(Space, Space.id == Project.space_id)
        .where(Project.id == project_id, Project.deleted_at.is_(None), Space.deleted_at.is_(None))
    )
    if project is None:
        raise NotFound()
    return project


async def delete_project(db: AsyncSession, project: Project) -> None:
    project.deleted_at = _now()
    await db.commit()


async def set_project_members(
    db: AsyncSession, project: Project, member_ids: list[uuid.UUID]
) -> None:
    """Replace project membership. Project members must already be space members."""
    wanted = set(member_ids)
    unknown = wanted - await space_member_ids(db, project.space_id)
    if unknown:
        raise validation_error("member_ids must all be members of the space")
    await db.execute(delete(ProjectMember).where(ProjectMember.project_id == project.id))
    for uid in wanted:
        db.add(ProjectMember(project_id=project.id, user_id=uid))


# ---- invitations ----------------------------------------------------------------------


def invitation_status(inv: Invitation) -> Literal["pending", "accepted", "revoked"]:
    if inv.revoked_at is not None:
        return "revoked"
    return "accepted" if inv.accepted_at is not None else "pending"


def invitation_out(inv: Invitation) -> InvitationOut:
    return InvitationOut(
        id=inv.id,
        space_id=inv.space_id,
        phone=inv.phone,
        email=inv.email,
        role=inv.role,
        project_ids=list(inv.project_ids or []),
        status=invitation_status(inv),
        created_at=inv.created_at,
    )


async def create_invitation(
    db: AsyncSession,
    space: Space,
    inviter: User,
    *,
    identifier: Identifier,
    role: SpaceRole,
    name: str | None,
    project_ids: list[uuid.UUID],
) -> Invitation:
    """Create the user if needed, add memberships immediately, record the invitation."""
    unique_ids = list(dict.fromkeys(project_ids))
    if unique_ids:
        found = set(
            await db.scalars(
                select(Project.id).where(
                    Project.id.in_(unique_ids),
                    Project.space_id == space.id,
                    Project.deleted_at.is_(None),
                )
            )
        )
        if found != set(unique_ids):
            raise validation_error("project_ids must all be projects of this space")

    kind = identifier.kind
    user = await db.scalar(select(User).where(identifier.matches(User.phone, User.email)))
    now = _now()
    accepted: datetime | None = None
    if user is None:
        # Names are visible to other members: do not put a whole email address there.
        default_name = identifier.value if kind == "phone" else identifier.value.split("@")[0]
        user = User(**{kind: identifier.value}, name=name or default_name[:100], is_active=True)
        db.add(user)
        await db.flush()
    else:
        if not user.is_active:
            raise ApiError(409, "conflict", f"this {kind} belongs to a deactivated user")
        if await db.scalar(
            select(SpaceMember.user_id).where(
                SpaceMember.space_id == space.id, SpaceMember.user_id == user.id
            )
        ):
            raise ApiError(409, "conflict", f"this {kind} is already a member of the space")
        # A user who has logged in before has effectively "accepted" access already.
        if await db.scalar(select(AuthSession.id).where(AuthSession.user_id == user.id).limit(1)):
            accepted = now

    db.add(SpaceMember(space_id=space.id, user_id=user.id, role=role))
    for pid in unique_ids:
        db.add(ProjectMember(project_id=pid, user_id=user.id))
    inv = Invitation(
        space_id=space.id,
        phone=identifier.value if kind == "phone" else None,
        email=identifier.value if kind == "email" else None,
        name=name,
        role=role,
        project_ids=unique_ids,
        invited_by=inviter.id,
        accepted_at=accepted,
    )
    db.add(inv)
    await db.commit()
    await db.refresh(inv)
    return inv


async def revoke_invitation(db: AsyncSession, invitation_id: uuid.UUID) -> None:
    inv = await db.scalar(
        select(Invitation)
        .join(Space, Space.id == Invitation.space_id)
        .where(Invitation.id == invitation_id, Space.deleted_at.is_(None))
    )
    if inv is None:
        raise NotFound()
    if inv.revoked_at is not None:
        return  # idempotent
    if inv.accepted_at is not None:
        raise ApiError(409, "conflict", "invitation already accepted; remove the member instead")
    # Branch on the identifier: ``User.phone == None`` would match any email-only user.
    identifier = Identifier.of(phone=inv.phone, email=inv.email)
    user = await db.scalar(select(User).where(identifier.matches(User.phone, User.email)))
    if user is not None:
        # The user row is never deleted; only the access this invitation granted.
        await _delete_project_memberships(db, inv.space_id, user.id)
        await db.execute(
            delete(SpaceMember).where(
                SpaceMember.space_id == inv.space_id, SpaceMember.user_id == user.id
            )
        )
    inv.revoked_at = _now()
    await db.commit()
