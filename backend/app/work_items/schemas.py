"""Pydantic models matching docs/openapi.yaml (work-items tag)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, model_serializer

from app.models import RelationType, WorkItemKind, WorkPriority


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WorkItemFromMessage(_Strict):
    kind: WorkItemKind
    title: str | None = Field(default=None, min_length=1, max_length=200)
    priority: WorkPriority = WorkPriority.medium
    assignee_id: uuid.UUID | None = None
    create_in_plane: bool = True
    email_assignee: bool = False


class BugReportCreate(_Strict):
    kind: WorkItemKind = WorkItemKind.bug
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=20000)
    repro_steps: str | None = Field(default=None, max_length=20000)
    priority: WorkPriority = WorkPriority.medium
    assignee_id: uuid.UUID | None = None
    attachment_ids: Annotated[list[uuid.UUID], Field(max_length=10)] = Field(default_factory=list)
    voice_id: uuid.UUID | None = None
    blocked_by_ids: list[uuid.UUID] = Field(default_factory=list, max_length=50)
    create_in_plane: bool = True
    email_assignee: bool = False


class WorkItemPatch(_Strict):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=20000)
    priority: WorkPriority | None = None
    state_group: str | None = Field(
        default=None, pattern="^(backlog|unstarted|started|completed|cancelled)$"
    )
    state_id: str | None = Field(default=None, max_length=64)
    assignee_id: uuid.UUID | None = None
    due_date: date | None = None
    handover_note: str | None = Field(default=None, max_length=5000)
    handover_voice_id: uuid.UUID | None = None


class CommentCreate(_Strict):
    body: str = Field(default="", max_length=10000)
    attachment_ids: Annotated[list[uuid.UUID], Field(max_length=10)] = Field(default_factory=list)
    voice_id: uuid.UUID | None = None


class RelationCreate(_Strict):
    type: RelationType
    work_item_id: uuid.UUID


class UserRef(BaseModel):
    id: uuid.UUID
    name: str
    avatar_url: str | None = None


class WorkItemRefOut(BaseModel):
    id: uuid.UUID
    title: str
    state_group: str | None = None


class WorkItemOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    kind: WorkItemKind
    title: str
    description: str
    repro_steps: str | None
    state_group: str
    state_name: str
    priority: str
    assignee: UserRef | None
    due_date: date | None
    labels: list[str]
    cycle: dict[str, Any] | None
    estimate_points: float | None
    checklist: list[dict[str, Any]]
    attachments: list[dict[str, Any]]
    voice: dict[str, Any] | None
    blocked_by: list[WorkItemRefOut]
    blocks: list[WorkItemRefOut]
    plane_issue_id: str | None
    plane_url: str | None
    source_message_id: uuid.UUID | None
    created_by: UserRef | None = None  # optional in the spec: absent for Plane-mirrored items
    created_at: datetime
    updated_at: datetime
    synced_at: datetime | None
    live_status: str

    @model_serializer(mode="wrap")
    def _omit_missing_creator(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if data.get("created_by") is None:
            data.pop("created_by", None)
        return data


class WorkItemPage(BaseModel):
    items: list[WorkItemOut]
    next_cursor: str | None


class CommentOut(BaseModel):
    id: uuid.UUID
    author: UserRef
    body: str
    attachments: list[dict[str, Any]]
    voice: dict[str, Any] | None
    plane_comment_id: str | None
    created_at: datetime
    edited_at: datetime | None


class CommentPage(BaseModel):
    items: list[CommentOut]
    next_cursor: str | None
