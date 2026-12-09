"""Superadmin Plane operations: link status, member mapping, manual invite (tag ``admin``).

The Plane API key and webhook secret are never accepted or returned here; they are entered via
``teamhub-admin plane-link`` and stored encrypted.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import DB, AppSettings
from app.api.errors import ApiError
from app.auth.deps import require_superadmin
from app.config import Settings
from app.models import PlaneLink, SpaceMember, User, UserPlaneMap
from app.plane.client import PlaneClient
from app.plane.errors import (
    PlaneAuthError,
    PlaneError,
    PlaneNotFoundError,
    PlaneValidationError,
)
from app.plane.models import PlaneUser
from app.plane_sync import service as ps
from app.schemas.plane import (
    PlaneInviteRequest,
    PlaneInviteResult,
    PlaneLinkStatus,
    PlaneMember,
    PlaneMemberMap,
    PlaneMemberMapping,
    PlaneMembersOverview,
)
from app.tenancy import NotFound
from app.tenancy import service as tenancy

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_superadmin)])


def get_plane_env(request: Request) -> ps.PlaneEnv:
    env: ps.PlaneEnv = request.app.state.plane_env
    return env


Env = Annotated[ps.PlaneEnv, Depends(get_plane_env)]


def _unavailable(exc: PlaneError) -> ApiError:
    # Only the exception class: Plane's response text is never echoed to API clients.
    return ApiError(502, "plane_unavailable", f"Plane request failed ({type(exc).__name__})")


async def _status(db: AsyncSession, settings: Settings, space_id: uuid.UUID) -> PlaneLinkStatus:
    # Never derived from the request: behind a proxy that is the internal address, and it
    # follows the Host header.
    if not settings.public_base_url:
        raise ApiError(409, "conflict", "TEAMHUB_PUBLIC_BASE_URL is not set")
    link = await ps.get_link(db, space_id)
    url = f"{settings.public_base_url.rstrip('/')}/webhooks/plane/{space_id}"
    if link is None:
        return PlaneLinkStatus(linked=False, healthy=False, webhook_url=url)
    health = await ps.sync_health(db, space_id)
    return PlaneLinkStatus(
        linked=True,
        healthy=health.status == "ok",
        workspace_slug=link.workspace_slug,
        webhook_url=url,
        last_webhook_at=link.last_webhook_at,
        last_reconcile_at=link.last_reconcile_at,
    )


async def _require_link(db: AsyncSession, space_id: uuid.UUID) -> PlaneLink:
    link = await ps.get_link(db, space_id)
    if link is None:
        raise NotFound()
    return link


async def _client(db: AsyncSession, env: ps.PlaneEnv, space_id: uuid.UUID) -> PlaneClient:
    return await ps.get_client_for_space(db, space_id, env)


def _display(u: PlaneUser) -> str:
    return u.display_name or f"{u.first_name} {u.last_name}".strip()


@router.get("/spaces/{space_id}/plane-link", operation_id="adminGetPlaneLink")
async def admin_get_plane_link(
    space_id: uuid.UUID, db: DB, settings: AppSettings
) -> PlaneLinkStatus:
    await tenancy.admin_space(db, space_id)
    return await _status(db, settings, space_id)


@router.post("/spaces/{space_id}/plane-link", operation_id="adminCheckPlaneLink")
async def admin_check_plane_link(
    space_id: uuid.UUID, db: DB, settings: AppSettings, env: Env
) -> PlaneLinkStatus:
    await tenancy.admin_space(db, space_id)
    link = await ps.get_link(db, space_id)
    if link is None:
        return await _status(db, settings, space_id)
    client = await _client(db, env, space_id)
    error: PlaneError | None = None
    try:
        await ps.validate_credentials(client)
    except PlaneError as exc:
        error = exc
    finally:
        await client.aclose()
    link.last_error = ps.error_summary(error) if error else None
    await db.commit()
    if error is not None and not isinstance(error, PlaneAuthError | PlaneNotFoundError):
        raise _unavailable(error)
    # A rejected key is a valid answer to "is the link healthy?": report it, do not 502.
    return await _status(db, settings, space_id)


async def _mappings(db: AsyncSession, space_id: uuid.UUID) -> list[PlaneMemberMapping]:
    rows = (
        await db.execute(
            select(User, UserPlaneMap)
            .join(SpaceMember, SpaceMember.user_id == User.id)
            .outerjoin(
                UserPlaneMap,
                (UserPlaneMap.user_id == User.id) & (UserPlaneMap.space_id == space_id),
            )
            .where(SpaceMember.space_id == space_id)
            .order_by(SpaceMember.created_at, User.id)
        )
    ).all()
    return [
        PlaneMemberMapping(
            user_id=u.id,
            name=u.name,
            plane_member_id=m.plane_member_id if m else None,
            plane_member_email=m.plane_member_email if m else None,
        )
        for u, m in rows
    ]


@router.get("/spaces/{space_id}/plane-members", operation_id="adminListPlaneMembers")
async def admin_list_plane_members(space_id: uuid.UUID, db: DB, env: Env) -> PlaneMembersOverview:
    await tenancy.admin_space(db, space_id)
    await _require_link(db, space_id)
    client = await _client(db, env, space_id)
    try:
        members = await client.list_workspace_members()
    except PlaneError as exc:
        raise _unavailable(exc) from None
    finally:
        await client.aclose()
    return PlaneMembersOverview(
        plane_members=[
            PlaneMember(id=str(m.id), display_name=_display(m), email=m.email) for m in members
        ],
        mappings=await _mappings(db, space_id),
    )


@router.put("/spaces/{space_id}/plane-members/{user_id}", operation_id="adminMapPlaneMember")
async def admin_map_plane_member(
    space_id: uuid.UUID, user_id: uuid.UUID, body: PlaneMemberMap, db: DB, env: Env
) -> PlaneMemberMapping:
    await tenancy.admin_space(db, space_id)
    await tenancy.get_membership(db, space_id, user_id)  # 404 unless the user is in the space
    user = await db.get(User, user_id)
    if user is None:
        raise NotFound()
    await _require_link(db, space_id)
    row = await db.get(UserPlaneMap, (space_id, user_id))
    if row is None:
        row = UserPlaneMap(space_id=space_id, user_id=user_id)
        db.add(row)
    if body.plane_member_id is None:
        row.plane_member_id = None
        if row.plane_invitation_id is None:
            row.plane_member_email = None
    else:
        client = await _client(db, env, space_id)
        try:
            members = await client.list_workspace_members()
        except PlaneError as exc:
            raise _unavailable(exc) from None
        finally:
            await client.aclose()
        wanted = body.plane_member_id.lower()
        match = next((m for m in members if str(m.id).lower() == wanted), None)
        if match is None:
            raise ApiError(
                400, "validation_error", "plane_member_id is not a member of the workspace"
            )
        taken = await db.scalar(
            select(UserPlaneMap.user_id).where(
                UserPlaneMap.space_id == space_id,
                UserPlaneMap.plane_member_id == str(match.id),
                UserPlaneMap.user_id != user_id,
            )
        )
        if taken is not None:
            raise ApiError(
                400, "validation_error", "plane member is already mapped to another user"
            )
        row.plane_member_id = str(match.id)
        row.plane_member_email = match.email
    await db.commit()
    return PlaneMemberMapping(
        user_id=user_id,
        name=user.name,
        plane_member_id=row.plane_member_id,
        plane_member_email=row.plane_member_email,
    )


@router.post("/users/{user_id}/plane-invite", operation_id="adminPlaneInvite")
async def admin_plane_invite(
    user_id: uuid.UUID, body: PlaneInviteRequest, db: DB, env: Env
) -> PlaneInviteResult:
    space_id = body.space_id
    await tenancy.admin_space(db, space_id)
    await tenancy.get_membership(db, space_id, user_id)
    user = await db.get(User, user_id)
    if user is None:
        raise NotFound()
    await _require_link(db, space_id)
    email = body.email.lower()

    row = await db.get(UserPlaneMap, (space_id, user_id))
    if row is not None and row.plane_member_id:
        return PlaneInviteResult(status="mapped", plane_invitation_id=row.plane_invitation_id)
    clash = await db.scalar(
        select(UserPlaneMap.user_id).where(
            UserPlaneMap.space_id == space_id,
            UserPlaneMap.user_id != user_id,
            func.lower(UserPlaneMap.plane_member_email) == email,
        )
    )
    if clash is not None:
        raise ApiError(
            409, "conflict", "this email is already used for another member's Plane link"
        )
    if row is None:
        row = UserPlaneMap(space_id=space_id, user_id=user_id)
        db.add(row)
    # Emails are unique sign-in identifiers: never copy one that belongs to somebody else.
    if user.email is None and not await db.scalar(
        select(User.id).where(func.lower(User.email) == email)
    ):
        user.email = email

    client = await _client(db, env, space_id)
    try:
        members = await client.list_workspace_members()
        existing = next((m for m in members if (m.email or "").lower() == email), None)
        if existing is not None:
            row.plane_member_id = str(existing.id)
            row.plane_member_email = existing.email or email
            await db.commit()
            return PlaneInviteResult(status="already_member")
        try:
            invitation = await client.create_invitation(email)
            invitation_id = str(invitation.id)
        except PlaneValidationError:
            # Plane refuses a repeat invite for the same email: reuse the existing one.
            found = next(
                (i for i in await client.list_invitations() if i.email.lower() == email), None
            )
            if found is None:
                raise
            invitation_id = str(found.id)
    except PlaneError as exc:
        await db.rollback()
        raise _unavailable(exc) from None
    finally:
        await client.aclose()
    row.plane_member_email = email
    row.plane_invitation_id = invitation_id
    row.invited_at = ps.now()
    await db.commit()
    return PlaneInviteResult(status="invited", plane_invitation_id=invitation_id)
