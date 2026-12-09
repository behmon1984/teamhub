"""Seam between messaging (T7) and media/voice (T9), wired in T8.

``link_media`` validates and links uploads to a message (rules in ``app.media.linking``);
``load_media`` returns the Attachment / VoiceNote payloads exactly as ``app/api/v1/media.py``
builds them. Voice payloads carry a signed ``audio_url``, so routes pass ``MediaUrls``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.media.linking import claim_media
from app.models import Attachment, Message, MessageAttachment, VoiceNote

MediaDict = dict[str, Any]


@dataclass(frozen=True)
class MediaUrls:
    """What is needed to sign media URLs outside a request handler."""

    settings: Settings
    base_url: str


def media_urls(request: Request) -> MediaUrls:
    from app.api.v1.media import base_url_for

    settings: Settings = request.app.state.settings
    return MediaUrls(settings, base_url_for(request, settings))


def voice_payload(voice: VoiceNote, urls: MediaUrls | None) -> MediaDict:
    from app.api.v1.media import voice_out_for

    if urls is None:  # presence checks only (e.g. "does this message still have media?")
        return {"id": str(voice.id), "status": voice.status.value, "audio_url": ""}
    return voice_out_for(voice, urls.settings, urls.base_url).model_dump(mode="json")


def attachment_payload(attachment: Attachment) -> MediaDict:
    from app.api.v1.media import attachment_out

    return attachment_out(attachment).model_dump(mode="json")


async def link_media(
    session: AsyncSession,
    *,
    space_id: uuid.UUID,
    author_id: uuid.UUID,
    attachment_ids: Sequence[uuid.UUID],
    voice_id: uuid.UUID | None,
    message_id: uuid.UUID | None = None,
) -> None:
    """Validate (author's own, same space or private, not yet linked) and link to a message."""
    attachments, voice = await claim_media(
        session,
        space_id=space_id,
        author_id=author_id,
        attachment_ids=attachment_ids,
        voice_id=voice_id,
    )
    if message_id is None:
        return
    for a in attachments:
        session.add(MessageAttachment(message_id=message_id, attachment_id=a.id))
    if voice is not None:
        message = await session.get(Message, message_id)
        if message is not None:
            message.voice_id = voice.id
    await session.flush()


async def load_media(
    session: AsyncSession, message_ids: Iterable[uuid.UUID], urls: MediaUrls | None = None
) -> dict[uuid.UUID, tuple[list[MediaDict], MediaDict | None]]:
    """``{message_id: (attachments as Attachment payloads, voice payload or None)}``."""
    ids = list(message_ids)
    out: dict[uuid.UUID, tuple[list[MediaDict], MediaDict | None]] = {m: ([], None) for m in ids}
    if not ids:
        return out
    rows = await session.execute(
        select(MessageAttachment.message_id, Attachment)
        .join(Attachment, Attachment.id == MessageAttachment.attachment_id)
        .where(MessageAttachment.message_id.in_(ids))
        .order_by(Attachment.created_at, Attachment.id)
    )
    for mid, attachment in rows.all():
        out[mid][0].append(attachment_payload(attachment))
    voices = await session.execute(
        select(Message.id, VoiceNote)
        .join(VoiceNote, VoiceNote.id == Message.voice_id)
        .where(Message.id.in_(ids))
    )
    for mid, voice in voices.all():
        out[mid] = (out[mid][0], voice_payload(voice, urls))
    return out
