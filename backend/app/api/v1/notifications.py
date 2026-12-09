"""Notification centre, preferences and Web Push subscription routes."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.api.deps import DB, AppSettings
from app.api.errors import ApiError
from app.api.pagination import Pagination, paginate
from app.auth.deps import CurrentUser
from app.models import Notification, PushSubscription
from app.notifications import push, service
from app.notifications.schemas import (
    NotificationPage,
    NotificationPrefsModel,
    NotificationUnreadCount,
    PushSubscriptionIn,
    PushSubscriptionOut,
    VapidKey,
)
from app.tenancy import NotFound

router = APIRouter(tags=["notifications"])

MAX_ENDPOINT_LEN = 1024


@router.get("/notifications", operation_id="listNotifications")
async def list_notifications(
    user: CurrentUser,
    db: DB,
    page: Pagination,
    unread_only: Annotated[bool, Query()] = False,
) -> NotificationPage:
    stmt = select(Notification).where(Notification.user_id == user.id)
    if unread_only:
        stmt = stmt.where(Notification.read_at.is_(None))
    stmt = stmt.order_by(Notification.created_at.desc(), Notification.id.desc())
    out = await paginate(db, stmt, page, lambda r: service.to_out(r[0]))
    return NotificationPage(**out)


@router.get("/notifications/preferences", operation_id="getNotificationPreferences")
async def get_preferences(user: CurrentUser, db: DB) -> NotificationPrefsModel:
    return await service.get_prefs(db, user.id)


@router.put("/notifications/preferences", operation_id="setNotificationPreferences")
async def set_preferences(
    body: NotificationPrefsModel, user: CurrentUser, db: DB
) -> NotificationPrefsModel:
    return await service.set_prefs(db, user.id, body)


@router.post("/notifications/read-all", operation_id="markAllNotificationsRead", status_code=204)
async def read_all(user: CurrentUser, db: DB) -> None:
    await service.mark_all_read(db, user.id)


@router.get("/notifications/unread-count", operation_id="getNotificationUnreadCount")
async def unread_count(user: CurrentUser, db: DB) -> NotificationUnreadCount:
    return NotificationUnreadCount(count=await service.unread_count(db, user.id))


@router.post(
    "/notifications/{notification_id}/read", operation_id="markNotificationRead", status_code=204
)
async def mark_read(notification_id: uuid.UUID, user: CurrentUser, db: DB) -> None:
    row = await db.scalar(
        select(Notification).where(
            Notification.id == notification_id, Notification.user_id == user.id
        )
    )
    if row is None:
        raise NotFound()
    if row.read_at is None:
        row.read_at = datetime.now(UTC)
        await db.commit()


@router.post("/push/subscriptions", operation_id="createPushSubscription", status_code=201)
async def create_subscription(
    body: PushSubscriptionIn, user: CurrentUser, db: DB, settings: AppSettings
) -> PushSubscriptionOut:
    endpoint = str(body.endpoint)
    if len(endpoint) > MAX_ENDPOINT_LEN or not push.endpoint_allowed(settings, endpoint):
        raise ApiError(
            422, "validation_error", "endpoint must be an https URL of a known push service"
        )
    values = {
        "user_id": user.id,
        "p256dh": body.keys.p256dh,
        "auth": body.keys.auth,
        "user_agent": body.user_agent,
        "failures": 0,
        "last_error": None,
    }
    # One row per endpoint: re-subscribing moves it to the caller.
    insert = pg_insert(PushSubscription).values(endpoint=endpoint, **values)
    stmt = insert.on_conflict_do_update(index_elements=["endpoint"], set_=values).returning(
        PushSubscription.id, PushSubscription.created_at
    )
    row = (await db.execute(stmt)).one()
    await db.commit()
    return PushSubscriptionOut(id=row.id, endpoint=endpoint, created_at=row.created_at)


@router.delete(
    "/push/subscriptions/{subscription_id}", operation_id="deletePushSubscription", status_code=204
)
async def delete_subscription(subscription_id: uuid.UUID, user: CurrentUser, db: DB) -> None:
    result = await db.execute(
        delete(PushSubscription).where(
            PushSubscription.id == subscription_id, PushSubscription.user_id == user.id
        )
    )
    await db.commit()
    if result.rowcount == 0:  # type: ignore[attr-defined]
        raise NotFound()


@router.get("/push/vapid-key", operation_id="getVapidKey")
async def vapid_key(user: CurrentUser, settings: AppSettings) -> VapidKey:
    if settings.vapid_public_key is None or settings.vapid_private_key is None:
        raise ApiError(404, "not_found", "Web Push is not configured")
    return VapidKey(public_key=settings.vapid_public_key.get_secret_value())
