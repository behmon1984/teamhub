"""Channels, messages, read markers and unread counts (tag ``messaging``)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import DB
from app.api.pagination import Pagination, paginate
from app.auth.deps import CurrentUser
from app.messaging import hooks, service
from app.messaging.access import ChannelAccess, channel_access_for, visible_channels
from app.messaging.broker import Broker, make_event
from app.messaging.media_link import media_urls
from app.messaging.schemas import (
    ChannelOut,
    MessageCreate,
    MessageEdit,
    MessageOut,
    MessagePage,
    ReadMarker,
    ReadStateOut,
    UnreadCountsOut,
)
from app.models import Channel, Message, Project, SpaceRole, User
from app.schemas.tenancy import Page
from app.tenancy import NotFound, space_access_for

router = APIRouter(tags=["messaging"])


def _broker(request: Request) -> Broker:
    broker: Broker = request.app.state.broker
    return broker


@router.get("/spaces/{space_id}/channels", operation_id="listChannels")
async def list_channels(
    space_id: uuid.UUID, user: CurrentUser, db: DB, page: Pagination
) -> Page[ChannelOut]:
    access = await space_access_for(db, user, space_id)
    stmt = (
        visible_channels(user)
        .add_columns(func.coalesce(Project.name, Channel.name))
        .where(Channel.space_id == access.space.id)
        .order_by(Channel.kind, func.coalesce(Project.name, Channel.name), Channel.id)
    )
    data = await paginate(db, stmt, page, lambda r: (r[0], r[1]))
    items = await service.channel_outs(db, user, data["items"])
    return Page[ChannelOut](items=[ChannelOut(**i) for i in items], next_cursor=data["next_cursor"])


@router.get("/channels/{channel_id}/messages", operation_id="listMessages")
async def list_messages(
    channel_id: uuid.UUID,
    request: Request,
    user: CurrentUser,
    db: DB,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    since: Annotated[datetime | None, Query()] = None,
    parent_id: Annotated[uuid.UUID | None, Query()] = None,
) -> MessagePage:
    access = await channel_access_for(db, user, channel_id)
    return await service.list_messages(
        db,
        access.channel,
        cursor=cursor,
        limit=limit,
        since=since,
        parent_id=parent_id,
        urls=media_urls(request),
    )


@router.post("/channels/{channel_id}/messages", operation_id="postMessage", status_code=201)
async def post_message(
    channel_id: uuid.UUID,
    body: MessageCreate,
    request: Request,
    user: CurrentUser,
    db: DB,
    response: Response,
) -> MessageOut:
    access = await channel_access_for(db, user, channel_id, SpaceRole.member)
    service.require_writable(access)
    message, created = await service.post_message(db, access, user, body)
    (out,) = await service.serialize_messages(db, [message], media_urls(request))
    if created:
        await service.publish_message_event(
            db, _broker(request), "message.created", access.channel, out
        )
        hooks.on_message_created(message, [m.user_id for m in out.mentions])
    return out


@router.post(
    "/channels/{channel_id}/read", operation_id="markChannelRead", response_model_exclude_none=True
)
async def mark_channel_read(
    channel_id: uuid.UUID, body: ReadMarker, request: Request, user: CurrentUser, db: DB
) -> ReadStateOut:
    access = await channel_access_for(db, user, channel_id)
    state = await service.mark_read(db, user, access.channel, body.last_read_message_id)
    event = make_event("read.updated", state.model_dump(mode="json", exclude_none=True))
    await _broker(request).publish_to_user(user.id, event)
    return state


async def _load_message(
    db: AsyncSession, user: User, message_id: uuid.UUID
) -> tuple[Message, ChannelAccess]:
    """Message + channel access (not visible -> 404, viewer -> 403 forbidden_role)."""
    message = await db.get(Message, message_id)
    if message is None:
        raise NotFound()
    return message, await channel_access_for(db, user, message.channel_id, SpaceRole.member)


@router.patch("/messages/{message_id}", operation_id="editMessage")
async def edit_message(
    message_id: uuid.UUID, body: MessageEdit, request: Request, user: CurrentUser, db: DB
) -> MessageOut:
    message, access = await _load_message(db, user, message_id)
    message = await service.edit_message(db, access, user, message, body)
    (out,) = await service.serialize_messages(db, [message], media_urls(request))
    await service.publish_message_event(
        db, _broker(request), "message.updated", access.channel, out
    )
    return out


@router.delete("/messages/{message_id}", operation_id="deleteMessage", status_code=204)
async def delete_message(
    message_id: uuid.UUID, request: Request, user: CurrentUser, db: DB
) -> Response:
    message, access = await _load_message(db, user, message_id)
    if await service.delete_message(db, access, user, message):
        (out,) = await service.serialize_messages(db, [message], media_urls(request))
        await service.publish_message_event(
            db, _broker(request), "message.deleted", access.channel, out
        )
    return Response(status_code=204)


@router.get("/unread", operation_id="getUnreadCounts")
async def get_unread_counts(user: CurrentUser, db: DB) -> UnreadCountsOut:
    return await service.unread_counts(db, user)
