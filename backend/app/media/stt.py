"""Pull-based STT job queue: enqueue, claim (lease), result, deadline sweeper, retry.

Every voice note carries a hard ``deadline_at``. Whatever the worker does (or fails to do),
a voice that is still queued/processing past its deadline is failed with ``stt_timeout`` by
the sweeper, so nothing waits indefinitely and the user always learns the outcome.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import object_session

from app.config import Settings
from app.events import record_event
from app.media import hooks
from app.models import SttJob, VoiceNote, VoiceStatus

# Delay before attempt N+1 after attempt N failed retryably (30 s, 2 min, 10 min).
BACKOFF_SECONDS = (30, 120, 600)
MAX_RETRIES = 5

# Stable error codes stored in ``voice_notes.error`` (documented on the VoiceNote schema).
STT_TIMEOUT = "stt_timeout"
STT_UNAVAILABLE = "stt_unavailable"
AUDIO_UNREADABLE = "audio_unreadable"
AUDIO_TOO_LARGE = "audio_too_large"
AUDIO_GONE = "audio_gone"
VOICE_ERRORS = frozenset(
    {STT_TIMEOUT, STT_UNAVAILABLE, AUDIO_UNREADABLE, AUDIO_TOO_LARGE, AUDIO_GONE}
)

_WORKER_CODES = {
    "stt_timeout": STT_TIMEOUT,
    "stt_unavailable": STT_UNAVAILABLE,
    "audio_too_large": AUDIO_TOO_LARGE,
    "too_large": AUDIO_TOO_LARGE,
    "audio_gone": AUDIO_GONE,
    "audio_unreadable": AUDIO_UNREADABLE,
    "decode_failed": AUDIO_UNREADABLE,
    "bad_command": AUDIO_UNREADABLE,
}


def map_error(error: str | None, retryable: bool) -> str:
    """Worker-posted error -> one of the stable voice codes. Free text never survives."""
    if error is not None and error in _WORKER_CODES:
        return _WORKER_CODES[error]
    return STT_UNAVAILABLE if retryable else AUDIO_UNREADABLE


class JobNotFound(Exception):
    pass


class JobConflict(Exception):
    pass


class VoiceNotFailed(Exception):
    pass


class RetryLimitReached(Exception):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


def enqueue(db: AsyncSession, voice: VoiceNote) -> SttJob:
    job = SttJob(voice_id=voice.id, status=VoiceStatus.queued, attempt=0, next_attempt_at=_now())
    db.add(job)
    return job


@dataclass
class Claimed:
    job: SttJob
    voice: VoiceNote


@dataclass
class Changes:
    """Voices touched by one operation; hooks fire only after the transaction committed."""

    updated: list[VoiceNote] = field(default_factory=list)
    failed: list[VoiceNote] = field(default_factory=list)

    def fail(self, voice: VoiceNote, code: str) -> None:
        voice.status, voice.error = VoiceStatus.failed, code
        session = object_session(voice)
        if session is not None and voice.space_id is not None:
            # Same transaction as the status change; ids and the stable code only, no text.
            record_event(
                session,
                voice.space_id,
                "stt",
                "stt.failed",
                f"Voice transcription failed ({code})",
                {"voice_id": voice.id, "code": code},
            )
        self.failed.append(voice)
        self.updated.append(voice)

    def touch(self, voice: VoiceNote) -> None:
        self.updated.append(voice)

    def fire_failed(self) -> None:
        for v in self.failed:
            hooks.on_voice_failed(v)

    def fire(self) -> None:
        for v in self.updated:
            hooks.on_voice_updated(v)
        self.fire_failed()


async def _expire_overdue(
    db: AsyncSession, now: datetime, changes: Changes, voice_id: uuid.UUID | None = None
) -> None:
    query = (
        select(SttJob, VoiceNote)
        .join(VoiceNote, VoiceNote.id == SttJob.voice_id)
        .where(
            SttJob.status.in_((VoiceStatus.queued, VoiceStatus.processing)),
            VoiceNote.deadline_at <= now,
        )
        .order_by(SttJob.created_at)
        .with_for_update(skip_locked=True, of=[SttJob, VoiceNote])
    )
    if voice_id is not None:
        query = query.where(VoiceNote.id == voice_id)
    for job, voice in (await db.execute(query)).all():
        job.status, job.lease_expires_at, job.last_error = VoiceStatus.failed, None, STT_TIMEOUT
        changes.fail(voice, STT_TIMEOUT)


async def expire_overdue(
    db: AsyncSession, now: datetime | None = None, voice_id: uuid.UUID | None = None
) -> list[VoiceNote]:
    """Fail every queued/processing voice whose deadline passed (``stt_timeout``).

    Returns the voices that were failed; ``on_voice_updated`` and ``on_voice_failed`` have
    fired once for each of them by the time this returns.
    """
    changes = Changes()
    await _expire_overdue(db, now or _now(), changes, voice_id)
    await db.commit()
    changes.fire()
    return changes.failed


async def _requeue_expired(
    db: AsyncSession, settings: Settings, now: datetime, changes: Changes
) -> None:
    """Jobs whose lease ran out go back to the queue (or fail once attempts are used up)."""
    rows = (
        await db.execute(
            select(SttJob)
            .where(SttJob.status == VoiceStatus.processing, SttJob.lease_expires_at < now)
            .order_by(SttJob.created_at)
            .with_for_update(skip_locked=True)
        )
    ).scalars()
    for job in rows:
        job.lease_expires_at = None
        job.last_error = "lease expired"
        voice = await db.get(VoiceNote, job.voice_id, with_for_update=True)
        if job.attempt >= settings.stt_max_attempts:
            job.status = VoiceStatus.failed
            if voice is not None:
                changes.fail(voice, STT_TIMEOUT)
        else:
            job.status, job.next_attempt_at = VoiceStatus.queued, now
            if voice is not None:
                voice.status = VoiceStatus.queued
                changes.touch(voice)


async def claim_next(db: AsyncSession, settings: Settings) -> Claimed | None:
    """Atomically lease the oldest due job. Concurrent claimers never get the same row."""
    now = _now()
    changes = Changes()
    await _expire_overdue(db, now, changes)
    await _requeue_expired(db, settings, now, changes)
    row = (
        await db.execute(
            select(SttJob, VoiceNote)
            .join(VoiceNote, VoiceNote.id == SttJob.voice_id)
            .where(
                SttJob.status == VoiceStatus.queued,
                SttJob.next_attempt_at <= now,
                VoiceNote.deadline_at > now,
            )
            .order_by(SttJob.next_attempt_at, SttJob.created_at)
            .limit(1)
            .with_for_update(skip_locked=True, of=[SttJob, VoiceNote])
        )
    ).first()
    if row is None:
        await db.commit()  # persist any expiries handled above
        changes.fire()
        return None
    job, voice = row
    job.status = VoiceStatus.processing
    job.attempt += 1
    lease = now + timedelta(seconds=settings.stt_lease_seconds)
    job.lease_expires_at = min(lease, voice.deadline_at)
    voice.status = VoiceStatus.processing
    voice.error = None
    await db.commit()
    changes.fire()
    return Claimed(job, voice)


async def record_result(
    db: AsyncSession,
    settings: Settings,
    job_id: uuid.UUID,
    *,
    status: str,
    transcript: str | None,
    duration_seconds: float | None,
    error: str | None,
    retryable: bool,
) -> VoiceNote:
    """Apply a worker result. The caller fires ``on_voice_updated``; ``on_voice_failed`` fires
    here (once) when the voice ends up failed."""
    now = _now()
    changes = Changes()
    job = (
        await db.execute(select(SttJob).where(SttJob.id == job_id).with_for_update())
    ).scalar_one_or_none()
    if job is None:
        raise JobNotFound
    if job.status != VoiceStatus.processing or job.lease_expires_at is None:
        raise JobConflict
    if job.lease_expires_at < now:
        raise JobConflict
    voice = await db.get(VoiceNote, job.voice_id, with_for_update=True)
    if voice is None:
        raise JobNotFound
    if duration_seconds is not None:
        voice.duration_seconds = duration_seconds
    job.lease_expires_at = None
    if status == "done":
        job.status = VoiceStatus.done
        job.last_error = None
        voice.status, voice.transcript, voice.error = VoiceStatus.done, transcript, None
    else:
        code = map_error(error, retryable)
        job.last_error = code
        if not retryable or job.attempt >= settings.stt_max_attempts:
            job.status = VoiceStatus.failed
            changes.fail(voice, code)
        elif voice.deadline_at <= now:
            job.status, job.last_error = VoiceStatus.failed, STT_TIMEOUT
            changes.fail(voice, STT_TIMEOUT)
        else:
            delay = BACKOFF_SECONDS[min(job.attempt - 1, len(BACKOFF_SECONDS) - 1)]
            job.status = VoiceStatus.queued
            job.next_attempt_at = min(now + timedelta(seconds=delay), voice.deadline_at)
            voice.status = VoiceStatus.queued
    await db.commit()
    changes.fire_failed()
    return voice


async def retry_voice(db: AsyncSession, settings: Settings, voice_id: uuid.UUID) -> VoiceNote:
    """Start a failed voice over: queued, fresh deadline, job reset to attempt 0."""
    now = _now()
    voice = (
        await db.execute(select(VoiceNote).where(VoiceNote.id == voice_id).with_for_update())
    ).scalar_one_or_none()
    if voice is None:
        raise JobNotFound
    if voice.status != VoiceStatus.failed:
        raise VoiceNotFailed
    if voice.retry_count >= MAX_RETRIES:
        raise RetryLimitReached
    job = (
        await db.execute(select(SttJob).where(SttJob.voice_id == voice.id).with_for_update())
    ).scalar_one_or_none()
    if job is None:
        job = enqueue(db, voice)
    job.status, job.attempt, job.lease_expires_at = VoiceStatus.queued, 0, None
    job.next_attempt_at, job.last_error = now, None
    voice.status, voice.error = VoiceStatus.queued, None
    voice.deadline_at = now + timedelta(seconds=settings.stt_deadline_seconds)
    voice.retry_count += 1
    await db.commit()
    hooks.on_voice_updated(voice)
    return voice
