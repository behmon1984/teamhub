"""Request/response models for the Plane admin surface (docs/openapi.yaml)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints

# Lightweight address check (the spec says `format: email`); deliverability is Plane's concern.
Email = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        max_length=254,
        pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
    ),
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PlaneLinkStatus(BaseModel):
    linked: bool
    healthy: bool
    workspace_slug: str | None = None
    webhook_url: str | None = None
    last_webhook_at: datetime | None = None
    last_reconcile_at: datetime | None = None


class PlaneMember(BaseModel):
    id: str
    display_name: str | None = None
    email: str | None = None


class PlaneMemberMapping(BaseModel):
    user_id: uuid.UUID
    name: str | None = None
    plane_member_id: str | None = None
    plane_member_email: str | None = None


class PlaneMembersOverview(BaseModel):
    plane_members: list[PlaneMember]
    mappings: list[PlaneMemberMapping]


class PlaneMemberMap(_Strict):
    plane_member_id: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None


class PlaneInviteRequest(_Strict):
    space_id: uuid.UUID
    email: Email


class PlaneInviteResult(BaseModel):
    status: Literal["invited", "already_member", "mapped"]
    plane_invitation_id: str | None = None


class SyncHealth(BaseModel):
    status: Literal["ok", "lagging", "down"]
    last_webhook_at: datetime | None = None
    last_reconcile_at: datetime | None = None
    pending_events: int = 0
