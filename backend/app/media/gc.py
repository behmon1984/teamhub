"""Garbage-collect uploads that were never linked to anything."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.media.storage import delete_file
from app.models import (
    Attachment,
    HandoverNote,
    Message,
    Note,
    Todo,
    VoiceNote,
    WorkItem,
    WorkItemComment,
)


@dataclass(frozen=True)
class GcResult:
    count: int
    bytes_total: int
    applied: bool


async def collect_unlinked(
    db: AsyncSession,
    media_dir: str,
    *,
    older_than: timedelta = timedelta(hours=24),
    apply: bool = False,
    now: datetime | None = None,
) -> GcResult:
    """Remove attachments with ``linked_at IS NULL`` older than ``older_than``.

    Dry-run by default: nothing is deleted unless ``apply`` is True. Rows go first (committed),
    then files, so a crash leaves at worst an orphan file, never a row pointing at nothing.
    """
    cutoff = (now or datetime.now(UTC)) - older_than
    rows = (
        await db.execute(
            select(Attachment.id, Attachment.storage_key, Attachment.size_bytes).where(
                Attachment.linked_at.is_(None), Attachment.created_at < cutoff
            )
        )
    ).all()
    total = sum(r.size_bytes for r in rows)
    if not apply or not rows:
        return GcResult(len(rows), total, False)
    await db.execute(delete(Attachment).where(Attachment.id.in_([r.id for r in rows])))
    await db.commit()
    for r in rows:
        delete_file(media_dir, r.storage_key)
    return GcResult(len(rows), total, True)


async def collect_orphan_voice(
    db: AsyncSession,
    media_dir: str,
    *,
    older_than: timedelta,
    apply: bool = False,
    now: datetime | None = None,
) -> GcResult:
    """Remove voice notes (and their audio) that no message, work item, comment, note, to-do or
    handover note references and that are older than ``older_than``.

    Opt-in (the CLI flag ``--orphan-voice-hours``); ``apply=False`` only counts. Deleting the
    attachment row cascades to the voice note and its STT job; files go after the commit.
    """
    cutoff = (now or datetime.now(UTC)) - older_than
    in_use = [
        select(model.voice_id).where(model.voice_id == VoiceNote.id).exists()
        for model in (Message, WorkItem, WorkItemComment, Note, Todo, HandoverNote)
    ]
    rows = (
        await db.execute(
            select(Attachment.id, Attachment.storage_key, Attachment.size_bytes)
            .join(VoiceNote, VoiceNote.attachment_id == Attachment.id)
            .where(VoiceNote.created_at < cutoff, ~or_(*in_use))
        )
    ).all()
    total = sum(r.size_bytes for r in rows)
    if not apply or not rows:
        return GcResult(len(rows), total, False)
    await db.execute(delete(Attachment).where(Attachment.id.in_([r.id for r in rows])))
    await db.commit()
    for r in rows:
        delete_file(media_dir, r.storage_key)
    return GcResult(len(rows), total, True)
