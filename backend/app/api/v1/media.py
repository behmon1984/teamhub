"""Uploads, attachment downloads, the signed media route and voice notes."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response
from sqlalchemy import func, select

from app.api.deps import DB, AppSettings
from app.api.errors import ApiError
from app.auth.deps import CurrentUser
from app.auth.ratelimit import hit
from app.config import Settings
from app.media import hooks, stt
from app.media.access import get_attachment_for, get_voice_for
from app.media.detect import RASTER_IMAGE_TYPES
from app.media.inspect import audio_duration, image_size
from app.media.signing import sign_media_url, verify_media_signature
from app.media.storage import (
    MediaError,
    StoredFile,
    delete_file,
    path_for,
    sanitize_filename,
    store_stream,
)
from app.models import (
    Attachment,
    AttachmentKind,
    Space,
    SpaceMember,
    SpaceRole,
    VoiceNote,
    VoiceStatus,
)
from app.schemas.media import AttachmentOut, AttachmentUrl, VoiceNoteOut
from app.tenancy import NotFound, space_access_for

router = APIRouter()

SpaceIdForm = Annotated[uuid.UUID | None, Form()]


def _api_error(exc: MediaError) -> ApiError:
    return ApiError(exc.status, exc.code, exc.detail)


async def _check_upload_space(
    db: DB, user: CurrentUser, space_id: uuid.UUID | None
) -> uuid.UUID | None:
    """Uploads into a space need role >= member: non-member 404, viewer 403.

    A private (space-less) upload needs membership of at least one live space (any role), so
    an account with no space cannot use the server as free storage."""
    if space_id is None:
        if not user.is_superadmin:
            member_somewhere = await db.scalar(
                select(SpaceMember.user_id)
                .join(Space, Space.id == SpaceMember.space_id)
                .where(SpaceMember.user_id == user.id, Space.deleted_at.is_(None))
                .limit(1)
            )
            if member_somewhere is None:
                raise ApiError(403, "forbidden_role", "join a space before uploading files")
        return None
    access = await space_access_for(db, user, space_id, SpaceRole.member)
    return access.space.id


async def _check_rate(db: DB, user: CurrentUser, bucket: str, limit: int) -> None:
    if not await hit(db, bucket, str(user.id), limit, timedelta(hours=1)):
        raise ApiError(429, "rate_limited", "too many uploads, try again later")


async def _quota_used(db: DB, user: CurrentUser) -> int:
    """Bytes of the user's own attachments, which include the audio of their voice notes."""
    used = await db.scalar(
        select(func.coalesce(func.sum(Attachment.size_bytes), 0)).where(
            Attachment.uploader_id == user.id
        )
    )
    return int(used or 0)


def _over_quota(settings: Settings, used: int, incoming: int = 0) -> bool:
    return settings.media_quota_bytes > 0 and used + incoming > settings.media_quota_bytes


def _quota_error() -> ApiError:
    return ApiError(413, "payload_too_large", "storage quota exceeded")


async def _ingest(
    settings: Settings, file: UploadFile, *, audio_only: bool, quota_used: int
) -> tuple[StoredFile, Path]:
    try:
        stored = await asyncio.to_thread(
            store_stream,
            settings.media_dir,
            file.file,
            max_bytes=settings.media_max_bytes,
            audio_only=audio_only,
        )
    except MediaError as exc:
        raise _api_error(exc) from None
    if _over_quota(settings, quota_used, stored.size_bytes):
        delete_file(settings.media_dir, stored.storage_key)
        raise _quota_error()
    return stored, path_for(settings.media_dir, stored.storage_key)


async def _admit(
    db: DB, user: CurrentUser, settings: Settings, space_id: uuid.UUID | None, bucket: str
) -> tuple[uuid.UUID | None, int]:
    """Checks that run before any bytes are stored: space, per-user rate, storage quota.
    Returns the target space and the bytes already used."""
    space = await _check_upload_space(db, user, space_id)
    limit = settings.voice_rate_per_hour if bucket == "voice" else settings.upload_rate_per_hour
    await _check_rate(db, user, f"upload:{bucket}", limit)
    used = await _quota_used(db, user)
    if _over_quota(settings, used):
        raise _quota_error()
    return space, used


def base_url_for(request: Request, settings: Settings) -> str:
    return settings.public_base_url or str(request.base_url)


def attachment_out(a: Attachment) -> AttachmentOut:
    return _attachment_out(a)


def _attachment_out(a: Attachment) -> AttachmentOut:
    return AttachmentOut(
        id=a.id,
        filename=a.filename,
        content_type=a.content_type,
        size_bytes=a.size_bytes,
        kind=a.kind,
        width=a.width,
        height=a.height,
        created_at=a.created_at,
    )


def voice_out(v: VoiceNote, request: Request, settings: Settings) -> VoiceNoteOut:
    return voice_out_for(v, settings, base_url_for(request, settings))


def voice_out_for(v: VoiceNote, settings: Settings, base_url: str) -> VoiceNoteOut:
    """Same payload as ``voice_out`` for callers that have no ``Request`` (messages, WS)."""
    signed = sign_media_url(settings, base_url, v.attachment_id)
    return VoiceNoteOut(
        id=v.id,
        status=v.status,
        transcript=v.transcript,
        language=v.language,
        duration_seconds=v.duration_seconds,
        audio_url=signed.url,
        error=v.error,
        created_at=v.created_at,
    )


@router.post("/uploads", operation_id="uploadAttachment", status_code=201, tags=["media"])
async def upload_attachment(
    user: CurrentUser,
    db: DB,
    settings: AppSettings,
    file: Annotated[UploadFile, File()],
    space_id: SpaceIdForm = None,
) -> AttachmentOut:
    space, used = await _admit(db, user, settings, space_id, "attachment")
    stored, path = await _ingest(settings, file, audio_only=False, quota_used=used)
    try:
        width = height = None
        if stored.detected.kind is AttachmentKind.image:
            width, height = await asyncio.to_thread(image_size, path)
        row = Attachment(
            space_id=space,
            uploader_id=user.id,
            filename=sanitize_filename(file.filename),
            content_type=stored.detected.content_type,
            size_bytes=stored.size_bytes,
            kind=stored.detected.kind,
            width=width,
            height=height,
            sha256=stored.sha256,
            storage_key=stored.storage_key,
        )
        db.add(row)
        await db.commit()
    except MediaError as exc:
        delete_file(settings.media_dir, stored.storage_key)
        raise _api_error(exc) from None
    except BaseException:
        delete_file(settings.media_dir, stored.storage_key)
        raise
    return _attachment_out(row)


@router.get(
    "/attachments/{attachment_id}",
    operation_id="getAttachment",
    tags=["media"],
    response_model=AttachmentUrl,
)
async def get_attachment(
    attachment_id: uuid.UUID,
    request: Request,
    user: CurrentUser,
    db: DB,
    settings: AppSettings,
    redirect: bool = True,
) -> Response:
    attachment = await get_attachment_for(db, user, attachment_id)
    signed = sign_media_url(settings, base_url_for(request, settings), attachment.id)
    if redirect:
        return RedirectResponse(signed.url, status_code=302, headers={"Cache-Control": "no-store"})
    body = AttachmentUrl(url=signed.url, expires_at=datetime.fromtimestamp(signed.expires_at, UTC))
    return Response(
        body.model_dump_json(), media_type="application/json", headers={"Cache-Control": "no-store"}
    )


@router.get("/media/{attachment_id}", include_in_schema=False)
async def download_media(
    attachment_id: uuid.UUID, exp: int, sig: str, db: DB, settings: AppSettings
) -> Response:
    """Signed, short-lived download. The signature is the credential (the worker and <img>
    tags cannot send a bearer token); it is only ever minted after a membership check and is
    bound to this attachment id, so replaying it for another id fails."""
    if not verify_media_signature(settings, attachment_id, exp, sig):
        raise NotFound()
    attachment = (
        await db.execute(select(Attachment).where(Attachment.id == attachment_id))
    ).scalar_one_or_none()
    if attachment is None:
        raise NotFound()
    path = path_for(settings.media_dir, attachment.storage_key)
    if not await asyncio.to_thread(path.is_file):
        raise NotFound()
    inline = attachment.content_type in RASTER_IMAGE_TYPES
    return FileResponse(
        path,
        media_type=attachment.content_type,
        filename=attachment.filename,
        content_disposition_type="inline" if inline else "attachment",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "private, max-age=60",
        },
    )


@router.post("/voice", operation_id="uploadVoice", status_code=202, tags=["voice"])
async def upload_voice(
    request: Request,
    user: CurrentUser,
    db: DB,
    settings: AppSettings,
    file: Annotated[UploadFile, File()],
    space_id: SpaceIdForm = None,
    context: Annotated[str | None, Form(max_length=40)] = None,
) -> VoiceNoteOut:
    space, used = await _admit(db, user, settings, space_id, "voice")
    stored, path = await _ingest(settings, file, audio_only=True, quota_used=used)
    try:
        duration = await asyncio.to_thread(audio_duration, path)
        if duration is not None and duration > settings.voice_max_seconds:
            raise ApiError(400, "voice_too_long", "voice note is longer than 5 minutes")
        attachment = Attachment(
            space_id=space,
            uploader_id=user.id,
            filename=sanitize_filename(file.filename, "voice"),
            content_type=stored.detected.content_type,
            size_bytes=stored.size_bytes,
            kind=AttachmentKind.audio,
            sha256=stored.sha256,
            storage_key=stored.storage_key,
            linked_at=datetime.now(UTC),  # owned by its voice note: never garbage-collected
        )
        db.add(attachment)
        await db.flush()
        voice = VoiceNote(
            space_id=space,
            author_id=user.id,
            attachment_id=attachment.id,
            duration_seconds=duration,
            status=VoiceStatus.queued,
            language=settings.locale,
            deadline_at=datetime.now(UTC) + timedelta(seconds=settings.stt_deadline_seconds),
        )
        db.add(voice)
        await db.flush()
        stt.enqueue(db, voice)
        await db.commit()
    except BaseException:
        await db.rollback()
        delete_file(settings.media_dir, stored.storage_key)
        raise
    hooks.on_voice_updated(voice)
    return voice_out(voice, request, settings)


@router.get("/voice/{voice_id}", operation_id="getVoice", tags=["voice"])
async def get_voice(
    voice_id: uuid.UUID, request: Request, user: CurrentUser, db: DB, settings: AppSettings
) -> VoiceNoteOut:
    voice = await get_voice_for(db, user, voice_id)
    if voice.status in (VoiceStatus.queued, VoiceStatus.processing):
        await stt.expire_overdue(db, voice_id=voice.id)  # never report a stale "queued"
    return voice_out(voice, request, settings)


@router.post("/voice/{voice_id}/retry", operation_id="retryVoice", status_code=202, tags=["voice"])
async def retry_voice(
    voice_id: uuid.UUID, request: Request, user: CurrentUser, db: DB, settings: AppSettings
) -> VoiceNoteOut:
    voice = await get_voice_for(db, user, voice_id)
    if voice.author_id != user.id:
        raise NotFound()  # same body as an unknown id
    try:
        voice = await stt.retry_voice(db, settings, voice.id)
    except stt.JobNotFound:
        raise NotFound() from None
    except stt.VoiceNotFailed:
        raise ApiError(409, "conflict", "only a failed voice note can be retried") from None
    except stt.RetryLimitReached:
        raise ApiError(429, "rate_limited", "too many retries for this voice note") from None
    return voice_out(voice, request, settings)
