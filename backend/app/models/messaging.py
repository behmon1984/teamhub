"""Messaging tables: channels, messages, mentions, per-user read markers.

Media (attachments, voice) is deliberately NOT modelled here; see ``app.messaging.media_link``.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, created_at_col, uuid_pk


class ChannelKind(enum.StrEnum):
    general = "general"
    project = "project"


class MessageKind(enum.StrEnum):
    chat = "chat"
    task = "task"
    bug = "bug"


CHANNEL_KIND_ENUM = Enum(
    ChannelKind, name="channel_kind", values_callable=lambda e: [m.value for m in e]
)
MESSAGE_KIND_ENUM = Enum(
    MessageKind, name="message_kind", values_callable=lambda e: [m.value for m in e]
)


class Channel(Base):
    __tablename__ = "channels"
    __table_args__ = (
        CheckConstraint(
            "(kind = 'general' AND project_id IS NULL) OR "
            "(kind = 'project' AND project_id IS NOT NULL)",
            name="ck_channels_kind_project",
        ),
        Index("ix_channels_space_id", "space_id"),
        Index(
            "uq_channels_one_general_per_space",
            "space_id",
            unique=True,
            postgresql_where=text("kind = 'general'"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    space_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), unique=True
    )
    kind: Mapped[ChannelKind] = mapped_column(CHANNEL_KIND_ENUM)
    name: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = created_at_col()
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("channel_id", "author_id", "client_id", name="uq_messages_client_id"),
        Index("ix_messages_channel_created", "channel_id", "created_at", "id"),
        Index("ix_messages_channel_updated", "channel_id", "updated_at", "id"),
        Index("ix_messages_parent_id", "parent_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    channel_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"))
    # One level of threading: a reply to a reply is attached to the root.
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE")
    )
    author_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[MessageKind] = mapped_column(MESSAGE_KIND_ENUM)
    body: Mapped[str] = mapped_column(Text, server_default="")
    client_id: Mapped[str | None] = mapped_column(String(100))
    # Set when the message is converted to a work item (T8); drives the badge.
    work_item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("work_items.id", ondelete="SET NULL")
    )
    voice_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("voice_notes.id", ondelete="SET NULL"), unique=True
    )
    # Origin marker for messages written through an integration ("mcp"); NULL for the apps.
    via: Mapped[str | None] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Bumped on create, edit and delete: drives ``since`` polling.
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MessageMention(Base):
    __tablename__ = "message_mentions"
    __table_args__ = (Index("ix_message_mentions_user_id", "user_id"),)

    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    offset: Mapped[int | None] = mapped_column(Integer)
    length: Mapped[int | None] = mapped_column(Integer)


class MessageAttachment(Base):
    __tablename__ = "message_attachments"

    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True
    )
    attachment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("attachments.id", ondelete="CASCADE"), primary_key=True, unique=True
    )


class ChannelRead(Base):
    __tablename__ = "channel_reads"

    channel_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("channels.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    last_read_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("messages.id", ondelete="SET NULL")
    )
    last_read_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
