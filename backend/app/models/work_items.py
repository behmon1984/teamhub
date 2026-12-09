"""Work items (task/bug) linked to Plane issues, relations, comments and handover notes."""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, created_at_col, uuid_pk


class WorkItemKind(enum.StrEnum):
    task = "task"
    bug = "bug"


class SyncState(enum.StrEnum):
    synced = "synced"
    syncing = "syncing"
    local_only = "local_only"
    error = "error"


class RelationType(enum.StrEnum):
    blocked_by = "blocked_by"
    blocks = "blocks"


class WorkPriority(enum.StrEnum):
    urgent = "urgent"
    high = "high"
    medium = "medium"
    low = "low"


def _enum(cls: type[enum.StrEnum], name: str) -> Enum:
    return Enum(cls, name=name, values_callable=lambda e: [m.value for m in e])


WORK_ITEM_KIND_ENUM = _enum(WorkItemKind, "work_item_kind")
SYNC_STATE_ENUM = _enum(SyncState, "work_item_sync_state")
RELATION_TYPE_ENUM = _enum(RelationType, "work_item_relation_type")
WORK_PRIORITY_ENUM = _enum(WorkPriority, "work_item_priority")


class WorkItem(Base):
    __tablename__ = "work_items"
    __table_args__ = (
        UniqueConstraint("space_id", "plane_issue_id", name="uq_work_items_space_plane_issue"),
        CheckConstraint("origin IN ('teamhub', 'plane')", name="ck_work_items_origin"),
        Index("ix_work_items_project_created", "project_id", "created_at", "id"),
        Index("ix_work_items_assignee_id", "assignee_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    space_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    kind: Mapped[WorkItemKind] = mapped_column(WORK_ITEM_KIND_ENUM)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, server_default="")
    repro_steps: Mapped[str | None] = mapped_column(Text)
    priority: Mapped[WorkPriority] = mapped_column(WORK_PRIORITY_ENUM)
    # TeamHub owns the assignee (ADR-0002 option A).
    assignee_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    due_date: Mapped[date | None] = mapped_column(Date)
    plane_issue_id: Mapped[str | None] = mapped_column(String(64))
    plane_sequence_id: Mapped[int | None] = mapped_column(Integer)
    source_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("messages.id", ondelete="SET NULL"), unique=True
    )
    # Used only while the item has no Plane issue (local_only); otherwise Plane is the truth.
    local_state_group: Mapped[str] = mapped_column(String(20), server_default="backlog")
    voice_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("voice_notes.id", ondelete="SET NULL"), unique=True
    )
    # NULL for items mirrored from a Plane-only issue (T12b): nobody in TeamHub created them.
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    # "teamhub" (created through the API) or "plane" (mirrored from an issue filed in Plane).
    origin: Mapped[str] = mapped_column(String(10), server_default="teamhub", default="teamhub")
    client_id: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sync_state: Mapped[SyncState] = mapped_column(SYNC_STATE_ENUM)
    last_sync_error: Mapped[str | None] = mapped_column(Text)


class WorkItemAttachment(Base):
    __tablename__ = "work_item_attachments"

    work_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("work_items.id", ondelete="CASCADE"), primary_key=True
    )
    attachment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("attachments.id", ondelete="CASCADE"), primary_key=True, unique=True
    )


class WorkItemRelation(Base):
    """One row per relation as the caller stated it.

    ``(A, B, blocked_by)`` = A is blocked by B; ``(A, B, blocks)`` = A blocks B. The same fact
    can be stored in either form; the service treats both as equal.
    """

    __tablename__ = "work_item_relations"
    __table_args__ = (Index("ix_work_item_relations_related_id", "related_id"),)

    work_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("work_items.id", ondelete="CASCADE"), primary_key=True
    )
    related_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("work_items.id", ondelete="CASCADE"), primary_key=True
    )
    type: Mapped[RelationType] = mapped_column(RELATION_TYPE_ENUM, primary_key=True)
    plane_synced: Mapped[bool] = mapped_column(Boolean, server_default="false")
    created_at: Mapped[datetime] = created_at_col()


class WorkItemComment(Base):
    __tablename__ = "work_item_comments"
    __table_args__ = (Index("ix_work_item_comments_item_created", "work_item_id", "created_at"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    work_item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("work_items.id", ondelete="CASCADE"))
    author_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    body: Mapped[str] = mapped_column(Text, server_default="")
    voice_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("voice_notes.id", ondelete="SET NULL"), unique=True
    )
    plane_comment_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = created_at_col()
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkItemCommentAttachment(Base):
    __tablename__ = "work_item_comment_attachments"

    comment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("work_item_comments.id", ondelete="CASCADE"), primary_key=True
    )
    attachment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("attachments.id", ondelete="CASCADE"), primary_key=True, unique=True
    )


class HandoverNote(Base):
    __tablename__ = "handover_notes"
    __table_args__ = (Index("ix_handover_notes_work_item_id", "work_item_id"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    work_item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("work_items.id", ondelete="CASCADE"))
    from_user: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    to_user: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    note: Mapped[str] = mapped_column(Text, server_default="")
    voice_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("voice_notes.id", ondelete="SET NULL"), unique=True
    )
    created_at: Mapped[datetime] = created_at_col()
