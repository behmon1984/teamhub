"""Media tables: attachments, voice notes and the pull-based STT job queue."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, created_at_col, uuid_pk


class AttachmentKind(enum.StrEnum):
    image = "image"
    video = "video"
    audio = "audio"


class VoiceStatus(enum.StrEnum):
    queued = "queued"
    processing = "processing"
    done = "done"
    failed = "failed"


def _enum(cls: type[enum.StrEnum], name: str) -> Enum:
    return Enum(cls, name=name, values_callable=lambda e: [m.value for m in e])


class Attachment(Base):
    __tablename__ = "attachments"
    __table_args__ = (
        Index("ix_attachments_unlinked", "created_at", postgresql_where="linked_at IS NULL"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    # NULL space = private to the uploader (the upload request carried no space).
    space_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("spaces.id", ondelete="CASCADE"), index=True
    )
    uploader_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    filename: Mapped[str] = mapped_column(String(120))
    content_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[AttachmentKind] = mapped_column(_enum(AttachmentKind, "attachment_kind"))
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(128), unique=True)
    created_at: Mapped[datetime] = created_at_col()
    # Set by whatever links the attachment to a message / work item (T7/T8).
    linked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class VoiceNote(Base):
    __tablename__ = "voice_notes"

    id: Mapped[uuid.UUID] = uuid_pk()
    space_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("spaces.id", ondelete="CASCADE"), index=True
    )
    author_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    attachment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("attachments.id", ondelete="CASCADE"), unique=True
    )
    duration_seconds: Mapped[float | None] = mapped_column(Float)
    status: Mapped[VoiceStatus] = mapped_column(_enum(VoiceStatus, "voice_status"))
    transcript: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str] = mapped_column(String(8), server_default="fa")
    error: Mapped[str | None] = mapped_column(String(500))
    # Hard limit for getting a transcript; past it the voice fails with ``stt_timeout``.
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    retry_count: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SttJob(Base):
    __tablename__ = "stt_jobs"
    __table_args__ = (Index("ix_stt_jobs_due", "status", "next_attempt_at"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    voice_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("voice_notes.id", ondelete="CASCADE"), unique=True
    )
    status: Mapped[VoiceStatus] = mapped_column(_enum(VoiceStatus, "stt_job_status"))
    attempt: Mapped[int] = mapped_column(Integer, server_default="0")
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_error: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = created_at_col()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
