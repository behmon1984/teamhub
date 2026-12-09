"""Claim uploaded attachments / voice notes for a message, work item or comment.

One rule set for every consumer: each id must be visible to the author (``app.media.access``),
uploaded by the author, belong to the target space or be the author's private space-less upload
(which is then bound to the space), and not already linked anywhere. Every failure (missing,
foreign, wrong space, already linked) yields the same generic 422 so ids cannot be probed.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ApiError
from app.media.access import _visible
from app.models import (
    Attachment,
    HandoverNote,
    Message,
    Note,
    Todo,
    User,
    VoiceNote,
    WorkItem,
    WorkItemComment,
)

GENERIC = "attachment_ids / voice_id are not available for this space"


def _invalid() -> ApiError:
    return ApiError(422, "validation_error", GENERIC)


async def _voice_in_use(db: AsyncSession, voice_id: uuid.UUID) -> bool:
    for model in (Message, WorkItem, WorkItemComment, Note, Todo):
        if await db.scalar(select(model.id).where(model.voice_id == voice_id).limit(1)) is not None:
            return True
    return (
        await db.scalar(select(HandoverNote.id).where(HandoverNote.voice_id == voice_id).limit(1))
        is not None
    )


async def claim_media(
    db: AsyncSession,
    *,
    space_id: uuid.UUID,
    author_id: uuid.UUID,
    attachment_ids: Sequence[uuid.UUID],
    voice_id: uuid.UUID | None,
) -> tuple[list[Attachment], VoiceNote | None]:
    """Validate and mark as linked. Flushes only; the caller commits (or rolls back)."""
    if not attachment_ids and voice_id is None:
        return [], None
    if len(set(attachment_ids)) != len(attachment_ids):
        raise _invalid()
    author = await db.get(User, author_id)
    if author is None:
        raise _invalid()
    now = datetime.now(UTC)

    attachments: list[Attachment] = []
    if attachment_ids:
        rows = {
            a.id: a
            for a in await db.scalars(
                select(Attachment)
                .where(Attachment.id.in_(attachment_ids), _visible(Attachment, author))
                .with_for_update()
            )
        }
        for aid in attachment_ids:
            a = rows.get(aid)
            if (
                a is None
                or a.uploader_id != author_id
                or a.linked_at is not None
                or a.space_id not in (None, space_id)
            ):
                raise _invalid()
            attachments.append(a)

    voice: VoiceNote | None = None
    if voice_id is not None:
        voice = await db.scalar(
            select(VoiceNote)
            .where(VoiceNote.id == voice_id, _visible(VoiceNote, author))
            .with_for_update()
        )
        if (
            voice is None
            or voice.author_id != author_id
            or voice.space_id not in (None, space_id)
            or await _voice_in_use(db, voice.id)
        ):
            raise _invalid()

    for a in attachments:
        a.linked_at = now
        a.space_id = space_id
    if voice is not None:
        voice.space_id = space_id
        voice_att = await db.get(Attachment, voice.attachment_id)
        if voice_att is not None:
            voice_att.space_id = space_id
    await db.flush()
    return attachments, voice
