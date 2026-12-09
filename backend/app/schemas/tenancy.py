"""Request/response models for spaces, projects, members and invitations (docs/openapi.yaml)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

from app.auth.identifier import Identifier
from app.models import SpaceRole
from app.schemas.auth import Email, Phone

T = TypeVar("T")

Name80 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class Page(BaseModel, Generic[T]):  # noqa: UP046 - pydantic generics need the classic form
    items: list[T]
    next_cursor: str | None


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SpaceOut(BaseModel):
    id: uuid.UUID
    name: str
    created_at: datetime
    my_role: SpaceRole


class AdminSpaceOut(BaseModel):
    id: uuid.UUID
    name: str
    created_at: datetime
    member_count: int
    project_count: int
    plane_linked: bool


class SpaceCreate(_Strict):
    name: Name80


class SpaceUpdate(_Strict):
    name: Name80 | None = None


class ProjectOut(BaseModel):
    id: uuid.UUID
    space_id: uuid.UUID
    name: str
    description: str | None = None
    hidden: bool
    created_at: datetime
    # Present only for the superadmin: routes serialise with response_model_exclude_none.
    plane_project_id: str | None = None


class ProjectCreate(_Strict):
    name: Name80
    description: str | None = None
    hidden: bool = False
    member_ids: list[uuid.UUID] | None = None
    plane_project_id: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None


class ProjectUpdate(_Strict):
    name: Name80 | None = None
    description: str | None = None
    hidden: bool | None = None
    member_ids: list[uuid.UUID] | None = None
    plane_project_id: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None


class MemberOut(BaseModel):
    user_id: uuid.UUID
    name: str
    role: SpaceRole
    joined_at: datetime
    # Only for space admins and the superadmin: routes serialise with exclude_none.
    phone: str | None = None
    # Superadmin member views only.
    email: str | None = None
    plane_member_id: str | None = None


class MemberRoleChange(_Strict):
    role: SpaceRole


class InvitationCreate(_Strict):
    phone: Phone | None = None
    email: Email | None = None
    role: SpaceRole
    name: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
        | None
    ) = None
    project_ids: list[uuid.UUID] | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> InvitationCreate:
        Identifier.of(phone=self.phone, email=self.email)
        return self

    @property
    def identifier(self) -> Identifier:
        return Identifier.of(phone=self.phone, email=self.email)


class InvitationOut(BaseModel):
    id: uuid.UUID
    space_id: uuid.UUID
    phone: str | None
    email: str | None
    role: SpaceRole
    project_ids: list[uuid.UUID]
    status: Literal["pending", "accepted", "revoked"]
    created_at: datetime
