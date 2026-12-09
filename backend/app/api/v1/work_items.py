"""Work items: message -> task/bug, bug form, mirror, update, comments, relations."""

from __future__ import annotations

import base64
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request, Response

from app.api.deps import DB, AppSettings
from app.api.errors import ApiError
from app.api.pagination import Pagination
from app.auth.deps import CurrentUser
from app.messaging import service as msg_service
from app.messaging.access import channel_access_for
from app.messaging.broker import Broker
from app.messaging.media_link import media_urls
from app.models import Message, SpaceRole, WorkItem, WorkItemKind
from app.plane_sync.service import PlaneEnv
from app.tenancy import NotFound, project_access_for
from app.work_items import service
from app.work_items.badge import STATE_GROUPS
from app.work_items.schemas import (
    BugReportCreate,
    CommentCreate,
    CommentOut,
    CommentPage,
    RelationCreate,
    WorkItemFromMessage,
    WorkItemOut,
    WorkItemPage,
    WorkItemPatch,
)

router = APIRouter(tags=["work-items"])


def _env(request: Request) -> PlaneEnv:
    env: PlaneEnv = request.app.state.plane_env
    return env


def _broker(request: Request) -> Broker:
    broker: Broker = request.app.state.broker
    return broker


async def _out(
    request: Request, db: DB, user: CurrentUser, settings: AppSettings, item: WorkItem
) -> WorkItemOut:
    (out,) = await service.serialize_items(db, user, [item], settings, media_urls(request))
    return out


@router.post(
    "/messages/{message_id}/work-item",
    operation_id="createWorkItemFromMessage",
    status_code=201,
)
async def create_work_item_from_message(
    message_id: uuid.UUID,
    body: WorkItemFromMessage,
    request: Request,
    user: CurrentUser,
    db: DB,
    settings: AppSettings,
) -> WorkItemOut:
    message = await db.get(Message, message_id)
    if message is None or message.deleted_at is not None:
        raise NotFound()
    access = await channel_access_for(db, user, message.channel_id, SpaceRole.member)
    if access.channel.project_id is None:
        raise ApiError(
            422, "validation_error", "only messages of a project channel can become work items"
        )
    pa = await project_access_for(db, user, access.channel.project_id, SpaceRole.member)
    item = await service.convert_message(
        db, user=user, message=message, pa=pa, body=body, env=_env(request)
    )
    broker = _broker(request)
    await db.refresh(message)
    (mout,) = await msg_service.serialize_messages(db, [message], media_urls(request))
    await msg_service.publish_message_event(db, broker, "message.updated", access.channel, mout)
    await service.publish_work_item_updated(db, broker, item)
    return await _out(request, db, user, settings, item)


@router.post("/projects/{project_id}/bug-reports", operation_id="createBugReport", status_code=201)
async def create_bug_report(
    project_id: uuid.UUID,
    body: BugReportCreate,
    request: Request,
    user: CurrentUser,
    db: DB,
    settings: AppSettings,
) -> WorkItemOut:
    pa = await project_access_for(db, user, project_id, SpaceRole.member)
    item = await service.create_bug_report(db, user=user, pa=pa, body=body, env=_env(request))
    await service.publish_work_item_updated(db, _broker(request), item)
    return await _out(request, db, user, settings, item)


@router.get("/projects/{project_id}/work-items", operation_id="listWorkItems")
async def list_work_items(
    project_id: uuid.UUID,
    request: Request,
    user: CurrentUser,
    db: DB,
    settings: AppSettings,
    page: Pagination,
    kind: Annotated[WorkItemKind | None, Query()] = None,
    state_group: Annotated[str | None, Query()] = None,
    assignee: Annotated[Literal["me"] | None, Query()] = None,
) -> WorkItemPage:
    if state_group is not None and state_group not in STATE_GROUPS:
        raise ApiError(400, "validation_error", "invalid state_group")
    pa = await project_access_for(db, user, project_id)
    rows, more = await service.list_items(
        db, user, pa.project, page, kind=kind, state_group=state_group, mine=assignee == "me"
    )
    items = await service.serialize_items(db, user, rows, settings, media_urls(request))

    next_cursor = (
        base64.urlsafe_b64encode(f"o:{page.cursor + page.limit}".encode()).decode()
        if more
        else None
    )
    return WorkItemPage(items=items, next_cursor=next_cursor)


@router.get("/work-items/{work_item_id}", operation_id="getWorkItem")
async def get_work_item(
    work_item_id: uuid.UUID, request: Request, user: CurrentUser, db: DB, settings: AppSettings
) -> WorkItemOut:
    item, _ = await service.load_item(db, user, work_item_id)
    return await _out(request, db, user, settings, item)


@router.patch("/work-items/{work_item_id}", operation_id="updateWorkItem")
async def update_work_item(
    work_item_id: uuid.UUID,
    body: WorkItemPatch,
    request: Request,
    user: CurrentUser,
    db: DB,
    settings: AppSettings,
) -> WorkItemOut:
    item, pa = await service.load_item(db, user, work_item_id, SpaceRole.member)
    item = await service.update_item(
        db, user=user, item=item, pa=pa, patch=body, env=_env(request), settings=settings
    )
    await service.publish_work_item_updated(db, _broker(request), item)
    return await _out(request, db, user, settings, item)


@router.get("/work-items/{work_item_id}/comments", operation_id="listComments")
async def list_comments(
    work_item_id: uuid.UUID, request: Request, user: CurrentUser, db: DB, page: Pagination
) -> CommentPage:
    item, _ = await service.load_item(db, user, work_item_id)
    items, more = await service.list_comments(db, item, page, media_urls(request))

    next_cursor = (
        base64.urlsafe_b64encode(f"o:{page.cursor + page.limit}".encode()).decode()
        if more
        else None
    )
    return CommentPage(items=items, next_cursor=next_cursor)


@router.post("/work-items/{work_item_id}/comments", operation_id="createComment", status_code=201)
async def create_comment(
    work_item_id: uuid.UUID,
    body: CommentCreate,
    request: Request,
    user: CurrentUser,
    db: DB,
) -> CommentOut:
    item, pa = await service.load_item(db, user, work_item_id, SpaceRole.member)
    comment = await service.create_comment(
        db, user=user, item=item, pa=pa, body=body, env=_env(request)
    )
    (out,) = await service.serialize_comments(db, [comment], media_urls(request))
    return out


@router.post("/work-items/{work_item_id}/relations", operation_id="addRelation", status_code=201)
async def add_relation(
    work_item_id: uuid.UUID,
    body: RelationCreate,
    request: Request,
    user: CurrentUser,
    db: DB,
    settings: AppSettings,
) -> WorkItemOut:
    item, pa = await service.load_item(db, user, work_item_id, SpaceRole.member)
    await service.add_relation(
        db,
        user=user,
        item=item,
        pa=pa,
        rtype=body.type,
        other_id=body.work_item_id,
        env=_env(request),
    )
    return await _out(request, db, user, settings, item)


@router.delete(
    "/work-items/{work_item_id}/relations/{related_id}",
    operation_id="removeRelation",
    status_code=204,
)
async def remove_relation(
    work_item_id: uuid.UUID, related_id: uuid.UUID, user: CurrentUser, db: DB
) -> Response:
    item, pa = await service.load_item(db, user, work_item_id, SpaceRole.member)
    service._require_writable(pa)
    await service.remove_relation(db, item=item, related_id=related_id)
    return Response(status_code=204)
