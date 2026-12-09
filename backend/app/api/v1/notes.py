"""Private notes and daily to-dos (tag ``notes-todos``). Owner-only."""

from __future__ import annotations

import uuid
from datetime import date as Date
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response

from app.api.deps import DB, AppSettings
from app.api.pagination import Pagination
from app.auth.deps import CurrentUser
from app.messaging.broker import Broker
from app.messaging.media_link import media_urls
from app.models import SpaceRole
from app.notes import service
from app.notes.service import (
    NoteOut,
    NotePage,
    NoteToWorkItem,
    NoteWrite,
    TodoOut,
    TodoPage,
    TodoWrite,
)
from app.plane_sync.service import PlaneEnv
from app.tenancy import project_access_for
from app.work_items import service as wi_service
from app.work_items.schemas import WorkItemOut

router = APIRouter(tags=["notes-todos"])


@router.get("/notes", operation_id="listNotes")
async def list_notes(request: Request, user: CurrentUser, db: DB, page: Pagination) -> NotePage:
    return await service.list_notes(db, user, page, media_urls(request))


@router.post("/notes", operation_id="createNote", status_code=201)
async def create_note(request: Request, body: NoteWrite, user: CurrentUser, db: DB) -> NoteOut:
    note = await service.create_note(db, user, body)
    (out,) = await service.serialize_notes(db, [note], media_urls(request))
    return out


@router.get("/notes/{note_id}", operation_id="getNote")
async def get_note(note_id: uuid.UUID, request: Request, user: CurrentUser, db: DB) -> NoteOut:
    note = await service.load_note(db, user, note_id)
    (out,) = await service.serialize_notes(db, [note], media_urls(request))
    return out


@router.patch("/notes/{note_id}", operation_id="updateNote")
async def update_note(
    note_id: uuid.UUID, body: NoteWrite, request: Request, user: CurrentUser, db: DB
) -> NoteOut:
    note = await service.load_note(db, user, note_id, lock=True)
    note = await service.update_note(db, user, note, body)
    (out,) = await service.serialize_notes(db, [note], media_urls(request))
    return out


@router.delete("/notes/{note_id}", operation_id="deleteNote", status_code=204)
async def delete_note(note_id: uuid.UUID, user: CurrentUser, db: DB) -> Response:
    note = await service.load_note(db, user, note_id)
    await service.delete_note(db, note)
    return Response(status_code=204)


@router.post("/notes/{note_id}/to-work-item", operation_id="noteToWorkItem", status_code=201)
async def note_to_work_item(
    note_id: uuid.UUID,
    body: NoteToWorkItem,
    request: Request,
    user: CurrentUser,
    db: DB,
    settings: AppSettings,
) -> WorkItemOut:
    note = await service.load_note(db, user, note_id, lock=True)
    pa = await project_access_for(db, user, body.project_id, SpaceRole.member)
    env: PlaneEnv = request.app.state.plane_env
    item = await service.convert_note(db, user=user, note=note, pa=pa, body=body, env=env)
    broker: Broker = request.app.state.broker
    await wi_service.publish_work_item_updated(db, broker, item)
    (out,) = await wi_service.serialize_items(db, user, [item], settings, media_urls(request))
    return out


@router.get("/todos", operation_id="listTodos")
async def list_todos(
    request: Request,
    user: CurrentUser,
    db: DB,
    page: Pagination,
    week_of: Annotated[Date | None, Query()] = None,
    date: Annotated[Date | None, Query()] = None,
) -> TodoPage:
    return await service.list_todos(db, user, page, media_urls(request), day=date, week_of=week_of)


@router.post("/todos", operation_id="createTodo", status_code=201)
async def create_todo(request: Request, body: TodoWrite, user: CurrentUser, db: DB) -> TodoOut:
    todo = await service.create_todo(db, user, body)
    (out,) = await service.serialize_todos(db, [todo], media_urls(request))
    return out


@router.patch("/todos/{todo_id}", operation_id="updateTodo")
async def update_todo(
    todo_id: uuid.UUID, body: TodoWrite, request: Request, user: CurrentUser, db: DB
) -> TodoOut:
    todo = await service.load_todo(db, user, todo_id)
    todo = await service.update_todo(db, user, todo, body)
    (out,) = await service.serialize_todos(db, [todo], media_urls(request))
    return out


@router.delete("/todos/{todo_id}", operation_id="deleteTodo", status_code=204)
async def delete_todo(todo_id: uuid.UUID, user: CurrentUser, db: DB) -> Response:
    todo = await service.load_todo(db, user, todo_id)
    await service.delete_todo(db, todo)
    return Response(status_code=204)
