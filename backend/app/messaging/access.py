"""Channel access: every message route resolves channel -> project/space via ``app.tenancy``."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Channel,
    ChannelKind,
    Project,
    ProjectMember,
    Space,
    SpaceMember,
    SpaceRole,
    User,
)
from app.tenancy import (
    NotFound,
    project_access_for,
    space_access_for,
    visible_projects_clause,
)


@dataclass(frozen=True)
class ChannelAccess:
    channel: Channel
    role: SpaceRole
    is_superadmin: bool
    read_only: bool  # archived project: readable, not writable


async def channel_access_for(
    db: AsyncSession, user: User, channel_id: uuid.UUID, min_role: SpaceRole | None = None
) -> ChannelAccess:
    """404 unless the caller may see the channel; 403 only for an insufficient role."""
    channel = await db.get(Channel, channel_id)
    if channel is None:
        raise NotFound()
    if channel.project_id is not None:
        pa = await project_access_for(db, user, channel.project_id, min_role)
        return ChannelAccess(channel, pa.space_role, pa.is_superadmin, pa.project.is_archived)
    sa = await space_access_for(db, user, channel.space_id, min_role)
    return ChannelAccess(channel, sa.role, sa.is_superadmin, False)


def visible_channels_clause(user: User):  # type: ignore[no-untyped-def]
    """Predicate for queries over ``Channel`` joined to ``Space`` and outer-joined ``Project``.

    The caller must also join ``SpaceMember`` for non-superadmins (see ``visible_channels``).
    """
    return or_(Channel.kind == ChannelKind.general, visible_projects_clause(user))


def visible_channels(user: User):  # type: ignore[no-untyped-def]
    stmt = (
        select(Channel)
        .join(Space, Space.id == Channel.space_id)
        .outerjoin(Project, Project.id == Channel.project_id)
        .where(Space.deleted_at.is_(None), visible_channels_clause(user))
    )
    if not user.is_superadmin:
        stmt = stmt.join(
            SpaceMember, (SpaceMember.space_id == Space.id) & (SpaceMember.user_id == user.id)
        )
    return stmt


async def channel_audience(db: AsyncSession, channel: Channel) -> set[uuid.UUID]:
    """Users who can see the channel RIGHT NOW (recomputed per event; never cached)."""
    space_ok = await db.scalar(
        select(Space.id).where(Space.id == channel.space_id, Space.deleted_at.is_(None))
    )
    if space_ok is None:
        return set()
    members = (
        select(SpaceMember.user_id)
        .join(User, User.id == SpaceMember.user_id)
        .where(SpaceMember.space_id == channel.space_id, User.is_active.is_(True))
    )
    if channel.project_id is not None:
        project = await db.scalar(
            select(Project).where(Project.id == channel.project_id, Project.deleted_at.is_(None))
        )
        if project is None:
            return set()
        if project.hidden:
            members = members.where(
                exists().where(
                    ProjectMember.project_id == project.id,
                    ProjectMember.user_id == SpaceMember.user_id,
                )
            )
    ids = set(await db.scalars(members))
    ids |= set(
        await db.scalars(
            select(User.id).where(User.is_superadmin.is_(True), User.is_active.is_(True))
        )
    )
    return ids
