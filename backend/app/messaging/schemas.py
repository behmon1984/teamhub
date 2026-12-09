"""Pydantic models matching docs/openapi.yaml (messaging tag)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
)

from app.models import ChannelKind, MessageKind


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MentionIn(_Strict):
    user_id: uuid.UUID
    offset: int | None = Field(default=None, ge=0)
    length: int | None = Field(default=None, ge=0)


class MessageCreate(_Strict):
    kind: MessageKind = MessageKind.chat
    body: str = Field(default="", max_length=10000)
    parent_id: uuid.UUID | None = None
    attachment_ids: Annotated[list[uuid.UUID], Field(max_length=10)] = Field(default_factory=list)
    voice_id: uuid.UUID | None = None
    mentions: list[MentionIn] = Field(default_factory=list, max_length=100)
    client_id: str | None = Field(default=None, min_length=1, max_length=100)


class MessageEdit(_Strict):
    body: str = Field(max_length=10000)
    mentions: list[MentionIn] | None = Field(default=None, max_length=100)


class ReadMarker(_Strict):
    last_read_message_id: uuid.UUID


class UserOut(BaseModel):
    id: uuid.UUID
    name: str
    avatar_url: str | None = None


class MentionOut(BaseModel):
    user_id: uuid.UUID
    offset: int | None = None
    length: int | None = None

    @model_serializer(mode="wrap")
    def _drop_none(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # Spec: offset/length are optional but not nullable, so omit them when absent.
        data: dict[str, Any] = handler(self)
        return {k: v for k, v in data.items() if v is not None}


class MessageOut(BaseModel):
    id: uuid.UUID
    channel_id: uuid.UUID
    parent_id: uuid.UUID | None
    author: UserOut
    kind: MessageKind
    body: str
    mentions: list[MentionOut]
    attachments: list[dict[str, Any]]
    voice: dict[str, Any] | None
    work_item: dict[str, Any] | None
    reply_count: int
    created_at: datetime
    edited_at: datetime | None
    deleted: bool


class ChannelOut(BaseModel):
    id: uuid.UUID
    space_id: uuid.UUID
    project_id: uuid.UUID | None
    kind: ChannelKind
    name: str
    unread_count: int
    last_message_at: datetime | None


class ReadStateOut(BaseModel):
    channel_id: uuid.UUID
    last_read_message_id: uuid.UUID | None = None
    unread_count: int


class ChannelUnread(BaseModel):
    channel_id: uuid.UUID
    unread_count: int
    mention_count: int


class UnreadCountsOut(BaseModel):
    total: int
    channels: list[ChannelUnread]


class MessagePage(BaseModel):
    items: list[MessageOut]
    next_cursor: str | None
