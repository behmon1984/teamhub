"""/v1/me routes: profile and own device sessions."""

from __future__ import annotations

import uuid

from fastapi import APIRouter
from sqlalchemy import select

from app.api.deps import DB
from app.api.errors import ApiError
from app.auth import service
from app.auth.deps import Auth, CurrentUser
from app.models import AuthSession
from app.notifications import service as notifications
from app.schemas.auth import Me, MeUpdate, SessionList, SessionOut

router = APIRouter(prefix="/me", tags=["me"])


@router.get("")
async def get_me(user: CurrentUser, db: DB) -> Me:
    return await service.build_me(db, user)


@router.patch("")
async def update_me(body: MeUpdate, user: CurrentUser, db: DB) -> Me:
    # The email is a sign-in credential and nothing here proves ownership of a new one, so it
    # is read-only for users (operators use ``app.cli set-email``). Sending it back is a no-op.
    if "email" in body.model_fields_set:
        wanted = None if body.email is None else body.email.strip().lower()
        current = None if user.email is None else user.email.lower()
        if wanted != current:
            raise ApiError(422, "email_change_not_allowed", "you cannot change your email")
    if "name" in body.model_fields_set and body.name is not None:
        user.name = body.name
    db.add(user)
    if body.notification_prefs is not None:
        # Same validation and partial-update semantics as PUT /notifications/preferences;
        # it commits the profile changes above in the same transaction.
        await notifications.set_prefs(db, user.id, body.notification_prefs)
    else:
        await db.commit()
    await db.refresh(user)
    return await service.build_me(db, user)


@router.get("/sessions")
async def list_sessions(ctx: Auth, db: DB) -> SessionList:
    rows = await db.scalars(
        select(AuthSession)
        .where(AuthSession.user_id == ctx.user.id, AuthSession.revoked_at.is_(None))
        .order_by(AuthSession.last_used_at.desc())
    )
    return SessionList(
        items=[
            SessionOut(
                id=s.id,
                device_name=s.device_name,
                user_agent=s.user_agent,
                ip=s.ip,
                created_at=s.created_at,
                last_used_at=s.last_used_at,
                current=s.id == ctx.session.id,
            )
            for s in rows
        ]
    )


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(session_id: uuid.UUID, ctx: Auth, db: DB) -> None:
    target = await db.scalar(
        select(AuthSession).where(AuthSession.id == session_id, AuthSession.user_id == ctx.user.id)
    )
    if target is None:
        raise ApiError(404, "not_found", "session not found")
    await service.revoke_session(db, target)
