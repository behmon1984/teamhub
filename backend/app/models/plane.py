"""Plane sync tables: per-space link, user mapping, received events, issue read cache."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, created_at_col, uuid_pk


class PlaneLink(Base):
    __tablename__ = "plane_links"

    space_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("spaces.id", ondelete="CASCADE"), primary_key=True
    )
    workspace_slug: Mapped[str] = mapped_column(String(100))
    api_key_enc: Mapped[bytes] = mapped_column(LargeBinary)
    webhook_secret_enc: Mapped[bytes] = mapped_column(LargeBinary)
    last_webhook_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_reconcile_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class UserPlaneMap(Base):
    __tablename__ = "user_plane_map"

    space_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("spaces.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    plane_member_id: Mapped[str | None] = mapped_column(String(64))
    plane_member_email: Mapped[str | None] = mapped_column(String(254))
    invited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    plane_invitation_id: Mapped[str | None] = mapped_column(String(64))


class PlaneEvent(Base):
    __tablename__ = "plane_events"
    __table_args__ = (
        UniqueConstraint("space_id", "body_sha256", name="uq_plane_events_space_body"),
        Index("ix_plane_events_pending", "space_id", postgresql_where="processed_at IS NULL"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    space_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    event: Mapped[str] = mapped_column(String(40))
    action: Mapped[str | None] = mapped_column(String(20))
    plane_id: Mapped[str | None] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    body_sha256: Mapped[str] = mapped_column(String(64))
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)


class IssueCache(Base):
    __tablename__ = "issue_cache"
    __table_args__ = (Index("ix_issue_cache_project_id", "project_id"),)

    space_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("spaces.id", ondelete="CASCADE"), primary_key=True
    )
    plane_issue_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    sequence_id: Mapped[int | None] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(Text)
    state_id: Mapped[str | None] = mapped_column(String(64))
    state_name: Mapped[str | None] = mapped_column(String(255))
    state_group: Mapped[str | None] = mapped_column(String(20))
    priority: Mapped[str | None] = mapped_column(String(20))
    plane_assignee_ids: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default="{}", default=list
    )
    label_names: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}", default=list)
    cycle_id: Mapped[str | None] = mapped_column(String(64))
    due_date: Mapped[date | None] = mapped_column(Date)
    plane_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when the issue enters the ``completed`` group; cleared when it leaves it.
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CycleCache(Base):
    """Plane cycles per project (name/dates), refreshed by reconcile; read by progress."""

    __tablename__ = "cycle_cache"

    space_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("spaces.id", ondelete="CASCADE"), primary_key=True
    )
    plane_cycle_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(255))
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
