"""``notify`` (the one entry point), preferences and the centre queries."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ApiError
from app.messaging.access import channel_access_for
from app.messaging.broker import make_event
from app.models import (
    NOTIFICATION_TYPES,
    Message,
    Notification,
    NotificationDelivery,
    NotificationPrefs,
    User,
    WorkItem,
)
from app.notifications import mailer, push, runtime
from app.notifications.schemas import (
    NotificationOut,
    NotificationPrefsModel,
    TargetOut,
)
from app.tenancy import project_access_for, space_access_for

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Target:
    kind: str  # message | work_item | project | space
    id: uuid.UUID


@dataclass(frozen=True)
class _Plan:
    """Per-recipient delivery plan, a plain snapshot safe to use after the request ended."""

    user_id: uuid.UUID
    notification_id: uuid.UUID | None  # None when the in-app centre is off
    type: str
    title: str
    body: str
    event: dict[str, object] | None  # ``notification.created`` payload (in-app only)
    target: tuple[str, uuid.UUID] | None
    email: bool
    push: bool


async def _can_see(
    db: AsyncSession, user: User, space_id: uuid.UUID | None, t: Target | None
) -> bool:
    """Re-check access at notify time: membership may have changed since the event.

    A notification without a target (e.g. ``voice_failed`` about the user's own upload) is not
    tied to a space resource, so there is nothing to re-check.
    """
    if t is None:
        return True
    try:
        if t.kind == "message":
            msg = await db.get(Message, t.id)
            if msg is None:
                return False
            await channel_access_for(db, user, msg.channel_id)
        elif t.kind == "work_item":
            item = await db.get(WorkItem, t.id)
            if item is None:
                return False
            await project_access_for(db, user, item.project_id)
        elif t.kind == "project":
            await project_access_for(db, user, t.id)
        elif t.kind == "space":
            await space_access_for(db, user, t.id)
        else:
            return False
    except ApiError:
        return False
    return True


def _effective_prefs(row: NotificationPrefs | None) -> tuple[bool, bool, bool, list[str]]:
    if row is None:
        return True, True, True, list(NOTIFICATION_TYPES)
    return row.in_app, row.email, row.web_push, list(row.events)


def _out(n: Notification) -> NotificationOut:
    target = (
        TargetOut(kind=n.target_kind, id=n.target_id) if n.target_kind and n.target_id else None
    )
    return NotificationOut(
        id=n.id,
        type=n.type,
        title=n.title,
        body=n.body,
        space_id=n.space_id,
        target=target,
        read=n.read_at is not None,
        created_at=n.created_at,
    )


async def notify(
    db: AsyncSession,
    *,
    user_ids: Iterable[uuid.UUID],
    type: str,  # noqa: A002 - mirrors the column / API field
    title: str,
    body: str = "",
    space_id: uuid.UUID | None,
    target: Target | None,
    actor_id: uuid.UUID | None,
    allow_email: bool = True,
) -> list[uuid.UUID]:
    """Create notifications, commit, then fan out in the background.

    Recipients are de-duplicated, the actor is dropped, users who can no longer see the target
    are dropped, and per-user preferences are honoured. Returns the notified user ids.
    """
    if type not in NOTIFICATION_TYPES:
        raise ValueError(f"unknown notification type {type!r}")
    ids = [u for u in dict.fromkeys(user_ids) if u != actor_id]
    if not ids:
        return []
    users = {
        u.id: u for u in await db.scalars(select(User).where(User.id.in_(ids), User.is_active))
    }
    prefs = {
        p.user_id: p
        for p in await db.scalars(
            select(NotificationPrefs).where(NotificationPrefs.user_id.in_(ids))
        )
    }
    notified: list[uuid.UUID] = []
    rows: list[tuple[uuid.UUID, Notification | None, bool, bool]] = []
    for uid in ids:
        user = users.get(uid)
        if user is None:
            continue
        in_app, email, web_push, events = _effective_prefs(prefs.get(uid))
        if type not in events:
            continue
        want_email, want_push = email and allow_email, web_push
        if not (in_app or want_email or want_push):
            continue
        if not await _can_see(db, user, space_id, target):
            continue
        row: Notification | None = None
        if in_app:
            row = Notification(
                id=uuid.uuid4(),
                user_id=uid,
                space_id=space_id,
                type=type,
                title=title[:300],
                body=body,
                target_kind=target.kind if target else None,
                target_id=target.id if target else None,
                actor_id=actor_id,
                created_at=datetime.now(UTC),
            )
            db.add(row)
        rows.append((uid, row, want_email, want_push))
        notified.append(uid)
    if not rows:
        return []
    await db.commit()
    plans = [
        _Plan(
            user_id=uid,
            notification_id=row.id if row else None,
            type=type,
            title=title,
            body=body,
            event=make_event("notification.created", _out(row).model_dump(mode="json"))
            if row
            else None,
            target=(target.kind, target.id) if target else None,
            email=want_email,
            push=want_push,
        )
        for uid, row, want_email, want_push in rows
    ]
    rt = runtime.get_runtime()
    if rt is None:
        log.debug("notification fan-out skipped: runtime not installed")
    else:
        runtime.spawn(_fan_out(rt, plans))
    return notified


# ---- background fan-out ---------------------------------------------------------------


async def _fan_out(rt: runtime.Runtime, plans: list[_Plan]) -> None:
    sessions = rt.sessionmaker
    for plan in plans:
        if plan.event is not None:
            try:
                await rt.broker.publish_to_user(plan.user_id, plan.event)
            except Exception as exc:
                log.error(
                    "notification.created publish failed", extra={"error": type(exc).__name__}
                )
        if sessions is None or not (plan.email or plan.push):
            continue
        async with sessions() as db:
            if plan.email:
                await _deliver_email(rt, db, plan)
            if plan.push:
                await _deliver_push(rt, db, plan)


def _log_delivery(
    db: AsyncSession, plan: _Plan, channel: str, status: str, error: str | None
) -> None:
    db.add(
        NotificationDelivery(
            notification_id=plan.notification_id,
            user_id=plan.user_id,
            type=plan.type,
            channel=channel,
            status=status,
            error=error[:100] if error else None,
        )
    )


async def _deliver_email(rt: runtime.Runtime, db: AsyncSession, plan: _Plan) -> None:
    try:
        address = await db.scalar(select(User.email).where(User.id == plan.user_id))
        result = await mailer.send_email(
            rt.settings,
            to=address,
            title=plan.title,
            body=plan.body,
            transport=rt.http_transport,
        )
        _log_delivery(db, plan, "email", result.status, result.error)
        if result.status == "failed":
            log.warning("email delivery failed", extra={"error": result.error})
        await db.commit()
    except Exception as exc:
        await db.rollback()
        log.error("email delivery crashed", extra={"error": type(exc).__name__})


async def _deliver_push(rt: runtime.Runtime, db: AsyncSession, plan: _Plan) -> None:
    try:
        result = await push.send_push(
            db,
            rt.settings,
            user_id=plan.user_id,
            ntype=plan.type,
            title=plan.title,
            target=plan.target,
        )
        _log_delivery(db, plan, "push", result.status, result.error)
        if result.status == "failed":
            log.warning("push delivery failed", extra={"error": result.error})
        await db.commit()
    except Exception as exc:
        await db.rollback()
        log.error("push delivery crashed", extra={"error": type(exc).__name__})


# ---- preferences ----------------------------------------------------------------------


async def get_prefs(db: AsyncSession, user_id: uuid.UUID) -> NotificationPrefsModel:
    in_app, email, web_push, events = _effective_prefs(await db.get(NotificationPrefs, user_id))
    return NotificationPrefsModel(in_app=in_app, email=email, web_push=web_push, events=events)


async def set_prefs(
    db: AsyncSession, user_id: uuid.UUID, body: NotificationPrefsModel
) -> NotificationPrefsModel:
    """Upsert; fields that are not sent keep their current value."""
    current = await get_prefs(db, user_id)
    values = {
        "in_app": current.in_app if body.in_app is None else body.in_app,
        "email": current.email if body.email is None else body.email,
        "web_push": current.web_push if body.web_push is None else body.web_push,
        "events": list(
            dict.fromkeys(body.events if body.events is not None else current.events or [])
        ),
    }
    stmt = pg_insert(NotificationPrefs).values(user_id=user_id, **values)
    await db.execute(stmt.on_conflict_do_update(index_elements=["user_id"], set_=values))
    await db.commit()
    return await get_prefs(db, user_id)


# ---- centre ---------------------------------------------------------------------------


async def unread_count(db: AsyncSession, user_id: uuid.UUID) -> int:
    count = await db.scalar(
        select(func.count())
        .select_from(Notification)
        .where(Notification.user_id == user_id, Notification.read_at.is_(None))
    )
    return int(count or 0)


async def mark_all_read(db: AsyncSession, user_id: uuid.UUID) -> None:
    await db.execute(
        update(Notification)
        .where(Notification.user_id == user_id, Notification.read_at.is_(None))
        .values(read_at=func.now())
    )
    await db.commit()


def to_out(n: Notification) -> NotificationOut:
    return _out(n)
