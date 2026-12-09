"""Notification centre rows, per-user preferences, Web Push subscriptions, delivery log."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, created_at_col, uuid_pk

NOTIFICATION_TYPES: tuple[str, ...] = (
    "mention",
    "assigned",
    "status_changed",
    "comment",
    "bug_reported",
    "handover",
    "digest",
    "voice_failed",
)

_ALL_EVENTS = "ARRAY['" + "','".join(NOTIFICATION_TYPES) + "']::text[]"


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (Index("ix_notifications_user_created", "user_id", "created_at", "id"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    space_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    type: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text, server_default="")
    target_kind: Mapped[str | None] = mapped_column(String(20))
    target_id: Mapped[uuid.UUID | None] = mapped_column()
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = created_at_col()
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NotificationPrefs(Base):
    __tablename__ = "notification_prefs"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    in_app: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    email: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    web_push: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    events: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text(_ALL_EVENTS))


class PushSubscription(Base):
    __tablename__ = "push_subscriptions"
    __table_args__ = (Index("ix_push_subscriptions_user_id", "user_id"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    endpoint: Mapped[str] = mapped_column(String(2048), unique=True)
    p256dh: Mapped[str] = mapped_column(String(256))
    auth: Mapped[str] = mapped_column(String(128))
    user_agent: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = created_at_col()
    last_error: Mapped[str | None] = mapped_column(String(100))
    failures: Mapped[int] = mapped_column(Integer, server_default="0")


class NotificationDelivery(Base):
    """One attempt per channel. ``notification_id`` is NULL when the user turned the in-app
    centre off (no centre row exists) but still wants email/push."""

    __tablename__ = "notification_deliveries"
    __table_args__ = (Index("ix_notification_deliveries_notification_id", "notification_id"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    notification_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("notifications.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    type: Mapped[str] = mapped_column(String(32))
    channel: Mapped[str] = mapped_column(String(10))  # email | push
    status: Mapped[str] = mapped_column(String(10))  # sent | failed | skipped
    error: Mapped[str | None] = mapped_column(String(100))
    attempted_at: Mapped[datetime] = created_at_col()
