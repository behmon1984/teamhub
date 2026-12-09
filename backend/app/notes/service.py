"""Private notes and daily to-dos. Every query is scoped by ``owner_id`` — no exceptions,
superadmins included; anything else is a 404 indistinguishable from an unknown id."""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, date, datetime, timedelta
from datetime import date as _Date
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import ApiError
from app.api.pagination import PageParams
from app.media.access import _visible
from app.media.linking import _voice_in_use
from app.messaging.media_link import MediaUrls, voice_payload
from app.models import Note, Todo, User, VoiceNote, WorkItem, WorkItemKind, WorkPriority
from app.plane_sync.service import PlaneEnv
from app.tenancy import NotFound, ProjectAccess
from app.work_items import service as wi_service

TITLE_MAX = 200
BODY_MAX = 50000
TODO_TEXT_MAX = 2000


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoteWrite(_Strict):
    title: str | None = Field(default=None, max_length=TITLE_MAX)
    body: str | None = Field(default=None, max_length=BODY_MAX)
    voice_id: uuid.UUID | None = None


class NoteToWorkItem(_Strict):
    project_id: uuid.UUID
    kind: str = Field(pattern="^(task|bug)$")
    assignee_id: uuid.UUID | None = None
    priority: str = Field(default="medium", pattern="^(urgent|high|medium|low)$")
    create_in_plane: bool = True


class TodoWrite(_Strict):
    text: str | None = Field(default=None, max_length=TODO_TEXT_MAX)
    date: _Date | None = None
    done: bool | None = None
    voice_id: uuid.UUID | None = None


class NoteOut(BaseModel):
    id: uuid.UUID
    title: str
    body: str
    voice: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime


class TodoOut(BaseModel):
    id: uuid.UUID
    text: str
    date: _Date
    done: bool
    voice: dict[str, Any] | None
    created_at: datetime


class NotePage(BaseModel):
    items: list[NoteOut]
    next_cursor: str | None


class TodoPage(BaseModel):
    items: list[TodoOut]
    next_cursor: str | None


def _invalid(detail: str) -> ApiError:
    return ApiError(422, "validation_error", detail)


def _next_cursor(page: PageParams, more: bool) -> str | None:
    if not more:
        return None
    return base64.urlsafe_b64encode(f"o:{page.cursor + page.limit}".encode()).decode()


def _no_nulls(body: BaseModel, *names: str) -> None:
    for n in names:
        if n in body.model_fields_set and getattr(body, n) is None:
            raise _invalid(f"{n} must not be null")


# ---- voice ----------------------------------------------------------------------------


async def claim_private_voice(
    db: AsyncSession, user: User, voice_id: uuid.UUID, *, current: uuid.UUID | None = None
) -> VoiceNote:
    """The caller's own voice note that is not linked anywhere else. One generic 422 for
    every failure so ids cannot be probed. Voice attachments are marked linked at upload
    (they are owned by their voice note), so there is nothing further to mark."""
    voice = await db.scalar(
        select(VoiceNote)
        .where(VoiceNote.id == voice_id, _visible(VoiceNote, user))
        .with_for_update()
    )
    if (
        voice is None
        or voice.author_id != user.id
        or (voice.id != current and await _voice_in_use(db, voice.id))
    ):
        raise _invalid("voice_id is not available")
    return voice


async def _voices(
    db: AsyncSession, ids: set[uuid.UUID | None], urls: MediaUrls | None
) -> dict[uuid.UUID, dict[str, Any]]:
    real = {i for i in ids if i is not None}
    if not real:
        return {}
    rows = await db.scalars(select(VoiceNote).where(VoiceNote.id.in_(real)))
    return {v.id: voice_payload(v, urls) for v in rows}


# ---- notes ----------------------------------------------------------------------------


async def load_note(
    db: AsyncSession, user: User, note_id: uuid.UUID, *, lock: bool = False
) -> Note:
    stmt = select(Note).where(
        Note.id == note_id, Note.owner_id == user.id, Note.deleted_at.is_(None)
    )
    if lock:
        stmt = stmt.with_for_update()
    note = await db.scalar(stmt)
    if note is None:
        raise NotFound()
    return note


async def serialize_notes(
    db: AsyncSession, notes: list[Note], urls: MediaUrls | None
) -> list[NoteOut]:
    voices = await _voices(db, {n.voice_id for n in notes}, urls)
    return [
        NoteOut(
            id=n.id,
            title=n.title,
            body=n.body,
            voice=voices.get(n.voice_id) if n.voice_id else None,
            created_at=n.created_at,
            updated_at=n.updated_at,
        )
        for n in notes
    ]


async def list_notes(
    db: AsyncSession, user: User, page: PageParams, urls: MediaUrls | None
) -> NotePage:
    rows = list(
        await db.scalars(
            select(Note)
            .where(Note.owner_id == user.id, Note.deleted_at.is_(None))
            .order_by(Note.created_at.desc(), Note.id.desc())
            .offset(page.cursor)
            .limit(page.limit + 1)
        )
    )
    items = await serialize_notes(db, rows[: page.limit], urls)
    return NotePage(items=items, next_cursor=_next_cursor(page, len(rows) > page.limit))


async def create_note(db: AsyncSession, user: User, body: NoteWrite) -> Note:
    _no_nulls(body, "title", "body")
    voice = await claim_private_voice(db, user, body.voice_id) if body.voice_id else None
    note = Note(
        owner_id=user.id,
        title=body.title or "",
        body=body.body or "",
        voice_id=voice.id if voice else None,
    )
    db.add(note)
    await _commit(db)
    await db.refresh(note)
    return note


async def update_note(db: AsyncSession, user: User, note: Note, body: NoteWrite) -> Note:
    _no_nulls(body, "title", "body")
    fields = body.model_fields_set
    if "voice_id" in fields and body.voice_id is not None:
        voice = await claim_private_voice(db, user, body.voice_id, current=note.voice_id)
        note.voice_id = voice.id
    if "title" in fields and body.title is not None:
        note.title = body.title
    if "body" in fields and body.body is not None:
        note.body = body.body
    note.updated_at = datetime.now(UTC)
    await _commit(db)
    await db.refresh(note)
    return note


async def convert_note(
    db: AsyncSession,
    *,
    user: User,
    note: Note,
    pa: ProjectAccess,
    body: NoteToWorkItem,
    env: PlaneEnv,
) -> WorkItem:
    """Note -> work item through T8's Plane-first ``create_item`` (one transaction)."""
    if note.work_item_id is not None:
        raise ApiError(409, "conflict", f"note already converted to work item {note.work_item_id}")
    first_line = note.body.strip().splitlines()[0] if note.body.strip() else ""
    title = (note.title.strip() or first_line)[:200]
    if not title:
        raise _invalid("the note has no title or text to use as a work item title")
    # The voice moves with the note: detach it here so the work item can claim it. Any failure
    # (Plane 502, claim 422) rolls this back with the rest of the transaction.
    voice_id = note.voice_id
    if voice_id is not None:
        note.voice_id = None
        await db.flush()
    return await wi_service.create_item(
        db,
        user=user,
        pa=pa,
        kind=WorkItemKind(body.kind),
        title=title,
        description=note.body,
        repro_steps=None,
        priority=WorkPriority(body.priority),
        assignee_id=body.assignee_id,
        attachment_ids=[],
        voice_id=voice_id,
        blocked_by_ids=[],
        create_in_plane=body.create_in_plane,
        email_assignee=False,
        source_message=None,
        env=env,
        source_note=note,
    )


async def delete_note(db: AsyncSession, note: Note) -> None:
    now = datetime.now(UTC)
    note.deleted_at = now
    note.updated_at = now
    await db.commit()


# ---- todos ----------------------------------------------------------------------------


async def load_todo(db: AsyncSession, user: User, todo_id: uuid.UUID) -> Todo:
    todo = await db.scalar(select(Todo).where(Todo.id == todo_id, Todo.owner_id == user.id))
    if todo is None:
        raise NotFound()
    return todo


async def serialize_todos(
    db: AsyncSession, todos: list[Todo], urls: MediaUrls | None
) -> list[TodoOut]:
    voices = await _voices(db, {t.voice_id for t in todos}, urls)
    return [
        TodoOut(
            id=t.id,
            text=t.text,
            date=t.date,
            done=t.done,
            voice=voices.get(t.voice_id) if t.voice_id else None,
            created_at=t.created_at,
        )
        for t in todos
    ]


def week_bounds(day: date) -> tuple[date, date]:
    """Saturday..Friday week containing ``day`` (Jalali week; dates stay Gregorian)."""
    start = day - timedelta(days=(day.weekday() - 5) % 7)
    return start, start + timedelta(days=6)


async def list_todos(
    db: AsyncSession,
    user: User,
    page: PageParams,
    urls: MediaUrls | None,
    *,
    day: date | None,
    week_of: date | None,
) -> TodoPage:
    if day is not None and week_of is not None:
        raise ApiError(400, "validation_error", "use either date or week_of, not both")
    stmt = select(Todo).where(Todo.owner_id == user.id)
    if day is not None:
        stmt = stmt.where(Todo.date == day)
    elif week_of is not None:
        start, end = week_bounds(week_of)
        stmt = stmt.where(Todo.date >= start, Todo.date <= end)
    rows = list(
        await db.scalars(
            stmt.order_by(Todo.date, Todo.sort_order, Todo.created_at, Todo.id)
            .offset(page.cursor)
            .limit(page.limit + 1)
        )
    )
    items = await serialize_todos(db, rows[: page.limit], urls)
    return TodoPage(items=items, next_cursor=_next_cursor(page, len(rows) > page.limit))


async def create_todo(db: AsyncSession, user: User, body: TodoWrite) -> Todo:
    _no_nulls(body, "text", "date", "done")
    if not body.text or not body.text.strip():
        raise _invalid("text is required")
    day = body.date or datetime.now(UTC).date()
    voice = await claim_private_voice(db, user, body.voice_id) if body.voice_id else None
    top = await db.scalar(
        select(func.max(Todo.sort_order)).where(Todo.owner_id == user.id, Todo.date == day)
    )
    todo = Todo(
        owner_id=user.id,
        text=body.text,
        date=day,
        done=bool(body.done),
        voice_id=voice.id if voice else None,
        sort_order=(top + 1) if top is not None else 0,
    )
    db.add(todo)
    await _commit(db)
    await db.refresh(todo)
    return todo


async def update_todo(db: AsyncSession, user: User, todo: Todo, body: TodoWrite) -> Todo:
    _no_nulls(body, "text", "date", "done")
    fields = body.model_fields_set
    if "text" in fields and body.text is not None and not body.text.strip():
        raise _invalid("text must not be empty")
    if "voice_id" in fields and body.voice_id is not None:
        voice = await claim_private_voice(db, user, body.voice_id, current=todo.voice_id)
        todo.voice_id = voice.id
    if "text" in fields and body.text is not None:
        todo.text = body.text
    if "date" in fields and body.date is not None:
        todo.date = body.date
    if "done" in fields and body.done is not None:
        todo.done = body.done
    todo.updated_at = datetime.now(UTC)
    await _commit(db)
    await db.refresh(todo)
    return todo


async def delete_todo(db: AsyncSession, todo: Todo) -> None:
    await db.delete(todo)
    await db.commit()


async def _commit(db: AsyncSession) -> None:
    try:
        await db.commit()
    except IntegrityError:  # lost a race for the same voice note
        await db.rollback()
        raise _invalid("voice_id is not available") from None
