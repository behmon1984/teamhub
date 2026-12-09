"""Typed (pydantic v2) models for the Plane REST API subset TeamHub uses.

Field names follow Plane 1.4.2's ``plane/api/serializers``.
Models ignore unknown fields so Plane adding fields never breaks us.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

Priority = Literal["urgent", "high", "medium", "low", "none"]
StateGroup = Literal["backlog", "unstarted", "started", "completed", "cancelled", "triage"]
RelationType = Literal[
    "blocking",
    "blocked_by",
    "duplicate",
    "relates_to",
    "start_before",
    "start_after",
    "finish_before",
    "finish_after",
]

# Workspace invitation roles (plane.app.permissions ROLE).
ROLE_ADMIN = 20
ROLE_MEMBER = 15
ROLE_GUEST = 5


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class Page[T](_Model):
    """One page of Plane's cursor pagination envelope (``BasePaginator``)."""

    results: list[T] = Field(default_factory=list)
    next_cursor: str | None = None
    prev_cursor: str | None = None
    next_page_results: bool = False
    prev_page_results: bool = False
    count: int | None = None
    total_results: int | None = None
    total_pages: int | None = None


class Project(_Model):
    id: UUID
    name: str
    identifier: str
    description: str | None = None
    network: int | None = None
    archived_at: datetime | None = None
    default_assignee: UUID | None = None
    project_lead: UUID | None = None
    cycle_view: bool | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class State(_Model):
    id: UUID
    name: str
    color: str | None = None
    group: StateGroup
    default: bool = False
    sequence: float | None = None
    project: UUID | None = None


class Label(_Model):
    id: UUID
    name: str
    color: str | None = None
    description: str | None = None
    parent: UUID | None = None
    project: UUID | None = None


class PlaneUser(_Model):
    """``UserLiteSerializer`` (+ ``role`` for workspace members)."""

    id: UUID
    first_name: str = ""
    last_name: str = ""
    email: str | None = None
    avatar: str | None = None
    avatar_url: str | None = None
    display_name: str = ""
    role: int | None = None


class WorkItem(_Model):
    id: UUID
    name: str
    sequence_id: int | None = None
    project: UUID | None = None
    workspace: UUID | None = None
    description_html: str | None = None
    priority: Priority = "none"
    state: UUID | None = None
    parent: UUID | None = None
    start_date: date | None = None
    target_date: date | None = None
    estimate_point: UUID | None = None
    point: int | None = None
    assignees: list[UUID] = Field(default_factory=list)
    labels: list[UUID] = Field(default_factory=list)
    type_id: UUID | None = None
    cycle_id: UUID | None = None
    completed_at: datetime | None = None
    archived_at: date | None = None
    is_draft: bool = False
    external_id: str | None = None
    external_source: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class Comment(_Model):
    id: UUID
    issue: UUID | None = None
    project: UUID | None = None
    comment_html: str = ""
    actor: UUID | None = None
    access: str | None = None
    external_id: str | None = None
    external_source: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    edited_at: datetime | None = None


class Cycle(_Model):
    id: UUID
    name: str
    description: str | None = None
    start_date: datetime | None = None
    end_date: datetime | None = None
    project: UUID | None = None
    total_issues: int | None = None
    completed_issues: int | None = None
    cancelled_issues: int | None = None
    started_issues: int | None = None
    unstarted_issues: int | None = None
    backlog_issues: int | None = None
    archived_at: datetime | None = None


class RelationRef(_Model):
    project_id: UUID
    issue_id: UUID


class WorkItemRelations(_Model):
    """``GET .../work-items/{id}/relations/`` response, grouped by relation type."""

    blocking: list[RelationRef] = Field(default_factory=list)
    blocked_by: list[RelationRef] = Field(default_factory=list)
    duplicate: list[RelationRef] = Field(default_factory=list)
    relates_to: list[RelationRef] = Field(default_factory=list)
    start_after: list[RelationRef] = Field(default_factory=list)
    start_before: list[RelationRef] = Field(default_factory=list)
    finish_after: list[RelationRef] = Field(default_factory=list)
    finish_before: list[RelationRef] = Field(default_factory=list)


class CreatedRelation(_Model):
    """Element of the 201 response of the create-relation endpoint."""

    id: UUID
    project_id: UUID | None = None
    sequence_id: int | None = None
    name: str | None = None
    relation_type: str | None = None
    state_id: UUID | None = None
    priority: str | None = None


class Invitation(_Model):
    id: UUID
    email: str
    role: int
    accepted: bool = False
    responded_at: datetime | None = None
    created_at: datetime | None = None


class PresignedPost(_Model):
    """``generate_presigned_post`` result: S3 form upload target."""

    url: str
    fields: dict[str, str]


class AttachmentUpload(_Model):
    """Response of the create-attachment endpoint (step 1 of the upload flow)."""

    upload_data: PresignedPost
    asset_id: UUID
    asset_url: str | None = None
    attachment: dict[str, Any] = Field(default_factory=dict)


# --- request payloads -------------------------------------------------------


class WorkItemCreate(BaseModel):
    """Create payload; only fields that are set are sent."""

    model_config = ConfigDict(extra="forbid")

    name: str
    description_html: str | None = None
    priority: Priority | None = None
    state: UUID | None = None
    parent: UUID | None = None
    assignees: list[UUID] | None = None
    labels: list[UUID] | None = None
    start_date: date | None = None
    target_date: date | None = None
    estimate_point: UUID | None = None
    external_id: str | None = None
    external_source: str | None = None


class WorkItemUpdate(BaseModel):
    """PATCH payload. ``model_fields_set`` decides what is sent, so ``None`` clears a field.

    ``assignees`` and ``labels`` REPLACE the whole set in Plane (delete + bulk_create).
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description_html: str | None = None
    priority: Priority | None = None
    state: UUID | None = None
    parent: UUID | None = None
    assignees: list[UUID] | None = None
    labels: list[UUID] | None = None
    start_date: date | None = None
    target_date: date | None = None
    estimate_point: UUID | None = None
