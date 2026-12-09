"""Per-space event feed (webhooks, reconcile, MCP calls, STT failures, system warnings)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, uuid_pk

EVENT_SOURCES = ("plane_webhook", "reconcile", "mcp", "system", "stt")


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        CheckConstraint(
            "source IN ('plane_webhook','reconcile','mcp','system','stt')", name="ck_events_source"
        ),
        Index("ix_events_space_created", "space_id", text("created_at DESC"), text("id DESC")),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    space_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(String(20))
    type: Mapped[str] = mapped_column(String(60))
    summary: Mapped[str] = mapped_column(Text, server_default="")
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
