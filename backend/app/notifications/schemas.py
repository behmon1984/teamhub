from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field

NotificationType = Literal[
    "mention",
    "assigned",
    "status_changed",
    "comment",
    "bug_reported",
    "handover",
    "digest",
    "voice_failed",
]
TargetKind = Literal["message", "work_item", "project", "space"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TargetOut(_Strict):
    kind: TargetKind
    id: uuid.UUID


class NotificationOut(_Strict):
    id: uuid.UUID
    type: NotificationType
    title: str
    body: str = ""
    space_id: uuid.UUID | None = None
    # The contract allows `space_id: null`, but `target` must be an object when present.
    target: TargetOut | None = Field(default=None, exclude_if=lambda v: v is None)
    read: bool
    created_at: datetime


class NotificationPage(_Strict):
    items: list[NotificationOut]
    next_cursor: str | None


class NotificationUnreadCount(_Strict):
    count: int


class NotificationPrefsModel(_Strict):
    in_app: bool | None = None
    email: bool | None = None
    web_push: bool | None = None
    events: list[NotificationType] | None = None


class PushKeys(_Strict):
    p256dh: str = Field(min_length=1, max_length=256)
    auth: str = Field(min_length=1, max_length=128)


class PushSubscriptionIn(_Strict):
    endpoint: AnyHttpUrl
    keys: PushKeys
    user_agent: str | None = Field(default=None, max_length=300)


class PushSubscriptionOut(_Strict):
    id: uuid.UUID
    endpoint: str
    created_at: datetime


class VapidKey(_Strict):
    public_key: str
