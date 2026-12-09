"""Turns domain hooks into notifications.

``install(app)`` wraps the existing single-function hooks once (like
``app.messaging.voice_events``). Each wrapper copies the plain values it needs while the hook
runs, then does the database work in a background task with its own session, so a request is
never slowed down or failed by notification problems.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from types import ModuleType
from typing import Any

from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Locale
from app.i18n import t
from app.media import hooks as media_hooks
from app.messaging import hooks as messaging_hooks
from app.models import (
    Channel,
    Message,
    SpaceMember,
    SpaceRole,
    User,
    VoiceNote,
    WorkItem,
    WorkItemComment,
)
from app.notifications import runtime
from app.notifications.service import Target, notify
from app.work_items import hooks as wi_hooks

log = logging.getLogger(__name__)
_MARK = "_teamhub_notifications"
_installed: set[str] = set()
# item id -> the form's "email assignee" toggle, between on_work_item_created and the
# on_work_item_assigned call that service makes right after it.
_email_on_create: dict[uuid.UUID, bool] = {}

VOICE_ERRORS = frozenset(
    {"stt_timeout", "stt_unavailable", "audio_unreadable", "audio_too_large", "audio_gone"}
)

Job = Callable[[AsyncSession], Awaitable[None]]


def _snippet(text: str, limit: int = 140) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _schedule(job: Job) -> None:
    rt = runtime.get_runtime()
    if rt is None:
        return

    async def run() -> None:
        sessions = rt.sessionmaker
        if sessions is None:
            return
        async with sessions() as db:
            await job(db)

    runtime.spawn(run())


def _locale() -> Locale:
    rt = runtime.get_runtime()
    return "en" if rt is None else rt.settings.locale


async def _name(db: AsyncSession, user_id: uuid.UUID | None) -> str:
    if user_id is None:
        return t("someone", _locale())
    name = await db.scalar(select(User.name).where(User.id == user_id))
    return name or t("someone", _locale())


# ---- jobs -----------------------------------------------------------------------------


async def notify_mentions(
    db: AsyncSession, message_id: uuid.UUID, mentioned: list[uuid.UUID]
) -> None:
    message = await db.get(Message, message_id)
    if message is None:
        return
    channel = await db.get(Channel, message.channel_id)
    if channel is None:
        return
    who = await _name(db, message.author_id)
    await notify(
        db,
        user_ids=mentioned,
        type="mention",
        title=t("notify.mention.title", _locale(), who=who),
        body=_snippet(message.body),
        space_id=channel.space_id,
        target=Target("message", message.id),
        actor_id=message.author_id,
    )


async def notify_assigned(
    db: AsyncSession,
    *,
    item_id: uuid.UUID,
    to_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    note: str | None,
    has_voice: bool,
    has_handover: bool,
    allow_email: bool,
) -> None:
    item = await db.get(WorkItem, item_id)
    if item is None:
        return
    who = await _name(db, actor_id)
    target = Target("work_item", item.id)
    await notify(
        db,
        user_ids=[to_id],
        type="assigned",
        title=t("notify.assigned.title", _locale(), title=item.title),
        body=t("notify.by", _locale(), who=who),
        space_id=item.space_id,
        target=target,
        actor_id=actor_id,
        allow_email=allow_email,
    )
    if has_handover:
        body = _snippet(note or "", 500)
        if has_voice:
            body = (body + "\n" if body else "") + t("notify.handover.voice", _locale())
        await notify(
            db,
            user_ids=[to_id],
            type="handover",
            title=t("notify.handover.title", _locale(), title=item.title),
            body=body,
            space_id=item.space_id,
            target=target,
            actor_id=actor_id,
            allow_email=allow_email,
        )


async def notify_status_changed(
    db: AsyncSession, *, item_id: uuid.UUID, actor_id: uuid.UUID, state_group: str | None
) -> None:
    item = await db.get(WorkItem, item_id)
    if item is None:
        return
    who = await _name(db, actor_id)
    body = t("notify.by", _locale(), who=who)
    if state_group:
        body += t("notify.status.new_state", _locale(), state=state_group)
    await notify(
        db,
        user_ids=[u for u in (item.assignee_id, item.created_by) if u is not None],
        type="status_changed",
        title=t("notify.status.title", _locale(), title=item.title),
        body=body,
        space_id=item.space_id,
        target=Target("work_item", item.id),
        actor_id=actor_id,
    )


async def notify_commented(
    db: AsyncSession, *, item_id: uuid.UUID, comment_id: uuid.UUID, actor_id: uuid.UUID
) -> None:
    item = await db.get(WorkItem, item_id)
    comment = await db.get(WorkItemComment, comment_id)
    if item is None or comment is None:
        return
    previous = list(
        await db.scalars(
            select(WorkItemComment.author_id)
            .where(WorkItemComment.work_item_id == item_id)
            .distinct()
        )
    )
    recipients = [u for u in (item.assignee_id, item.created_by, *previous) if u is not None]
    who = await _name(db, actor_id)
    await notify(
        db,
        user_ids=recipients,
        type="comment",
        title=t("notify.comment.title", _locale(), title=item.title),
        body=f"{who}: "
        + (
            _snippet(comment.body)
            if comment.body.strip()
            else t("notify.comment.attachment_only", _locale())
        ),
        space_id=item.space_id,
        target=Target("work_item", item.id),
        actor_id=actor_id,
    )


async def notify_bug_reported(db: AsyncSession, *, item_id: uuid.UUID, actor_id: uuid.UUID) -> None:
    item = await db.get(WorkItem, item_id)
    if item is None:
        return
    admins = list(
        await db.scalars(
            select(SpaceMember.user_id).where(
                SpaceMember.space_id == item.space_id, SpaceMember.role == SpaceRole.admin
            )
        )
    )
    who = await _name(db, actor_id)
    await notify(
        db,
        user_ids=admins,
        type="bug_reported",
        title=t("notify.bug.title", _locale(), title=item.title),
        body=t("notify.bug.body", _locale(), who=who),
        space_id=item.space_id,
        target=Target("work_item", item.id),
        actor_id=actor_id,
    )


async def notify_voice_failed(
    db: AsyncSession, *, author_id: uuid.UUID, space_id: uuid.UUID | None, error: str | None
) -> None:
    reason = error if error in VOICE_ERRORS else "default"
    await notify(
        db,
        user_ids=[author_id],
        type="voice_failed",
        title=t("voice_failed.title", _locale()),
        body=t(f"voice_failed.{reason}", _locale()),  # never transcript text
        space_id=space_id,
        target=None,
        actor_id=None,
    )


# ---- hook wrappers --------------------------------------------------------------------


def _wrap(module: ModuleType, name: str, make: Callable[..., Job | None]) -> None:
    original: Callable[..., None] | None = getattr(module, name, None)
    key = f"{module.__name__}.{name}"
    # Once per process: other wrappers may sit on top of ours, so the top-level mark alone
    # cannot tell whether this hook is already wired.
    if original is None or getattr(original, _MARK, False) or key in _installed:
        return
    _installed.add(key)

    def wrapper(*args: Any, **kwargs: Any) -> None:
        try:
            original(*args, **kwargs)
        finally:
            try:
                job = make(*args, **kwargs)
                if job is not None:
                    _schedule(job)
            except Exception as exc:  # a notification problem must never break the caller
                log.error("notification trigger failed", extra={"error": type(exc).__name__})

    setattr(wrapper, _MARK, True)
    setattr(module, name, wrapper)


def _on_message_created(message: Message, mentioned_user_ids: Any) -> Job | None:
    ids = list(mentioned_user_ids)
    if not ids:
        return None
    message_id = message.id
    return lambda db: notify_mentions(db, message_id, ids)


def _on_created(work_item: WorkItem, *, email_assignee: bool) -> Job | None:
    if work_item.assignee_id is not None:
        _email_on_create[work_item.id] = email_assignee
    return None


def _on_assigned(
    work_item: WorkItem,
    from_user: User | None,
    to_user: User | None,
    handover: Any,
    actor: User | None = None,
) -> Job | None:
    if to_user is None:
        return None
    item_id, to_id = work_item.id, to_user.id
    actor_id = actor.id if actor is not None else None
    note = handover.note if handover is not None else None
    has_voice = handover is not None and handover.voice_id is not None
    has_handover = handover is not None and bool((note or "").strip() or has_voice)
    allow_email = _email_on_create.pop(item_id, True)
    return lambda db: notify_assigned(
        db,
        item_id=item_id,
        to_id=to_id,
        actor_id=actor_id,
        note=note,
        has_voice=has_voice,
        has_handover=has_handover,
        allow_email=allow_email,
    )


def _on_status(work_item: WorkItem, actor: User, new_state_group: str | None) -> Job | None:
    item_id, actor_id = work_item.id, actor.id
    return lambda db: notify_status_changed(
        db, item_id=item_id, actor_id=actor_id, state_group=new_state_group
    )


def _on_comment(work_item: WorkItem, comment: WorkItemComment, actor: User) -> Job | None:
    item_id, comment_id, actor_id = work_item.id, comment.id, actor.id
    return lambda db: notify_commented(
        db, item_id=item_id, comment_id=comment_id, actor_id=actor_id
    )


def _on_bug(work_item: WorkItem, actor: User) -> Job | None:
    item_id, actor_id = work_item.id, actor.id
    return lambda db: notify_bug_reported(db, item_id=item_id, actor_id=actor_id)


def _on_voice_failed(voice: VoiceNote) -> Job | None:
    author_id, space_id, error = voice.author_id, voice.space_id, voice.error
    return lambda db: notify_voice_failed(db, author_id=author_id, space_id=space_id, error=error)


def install(app: FastAPI) -> None:
    runtime.set_runtime(runtime.Runtime(app))
    _wrap(messaging_hooks, "on_message_created", _on_message_created)
    _wrap(wi_hooks, "on_work_item_created", _on_created)
    _wrap(wi_hooks, "on_work_item_assigned", _on_assigned)
    _wrap(wi_hooks, "on_work_item_status_changed", _on_status)
    _wrap(wi_hooks, "on_work_item_commented", _on_comment)
    _wrap(wi_hooks, "on_bug_reported", _on_bug)
    _wrap(media_hooks, "on_voice_failed", _on_voice_failed)
