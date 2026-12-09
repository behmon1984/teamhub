"""Request/response models for auth and /me."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, StringConstraints, model_validator

from app.auth.email import normalize_email
from app.auth.identifier import Identifier
from app.auth.phone import normalize_digits, normalize_phone
from app.config import AuthMethodName
from app.notifications.schemas import NotificationPrefsModel

Phone = Annotated[str, AfterValidator(normalize_phone)]
Email = Annotated[str, AfterValidator(normalize_email)]
Code = Annotated[
    str, StringConstraints(min_length=4, max_length=8), AfterValidator(normalize_digits)
]
DeviceName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class _OneIdentifier(BaseModel):
    phone: Phone | None = None
    email: Email | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> _OneIdentifier:
        Identifier.of(phone=self.phone, email=self.email)
        return self

    @property
    def identifier(self) -> Identifier:
        return Identifier.of(phone=self.phone, email=self.email)


class OtpSendRequest(_OneIdentifier):
    pass


class AuthMethods(BaseModel):
    methods: list[AuthMethodName]


class OtpSendAccepted(BaseModel):
    retry_after_seconds: int


class OtpVerifyRequest(_OneIdentifier):
    code: Code
    device_name: DeviceName | None = None


class RefreshRequest(BaseModel):
    refresh_token: Annotated[str, StringConstraints(min_length=16, max_length=256)]


class Me(BaseModel):
    """Contract ``Me``: the profile plus the effective notification preferences."""

    id: uuid.UUID
    phone: str | None
    name: str
    email: str | None
    is_superadmin: bool
    notification_prefs: NotificationPrefsModel
    created_at: datetime


class TokenPair(BaseModel):
    access_token: str
    token_type: Literal["Bearer"] = "Bearer"  # noqa: S105
    expires_in: int
    refresh_token: str
    refresh_expires_at: datetime
    session_id: uuid.UUID
    user: Me


class MeUpdate(BaseModel):
    name: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
        | None
    ) = None
    # Read-only for users: accepted only to be compared with the current value, so no format
    # check (an address stored under older rules must still round-trip as a no-op).
    email: str | None = None
    notification_prefs: NotificationPrefsModel | None = None


def _omit_none(value: object) -> bool:
    return value is None


class SessionOut(BaseModel):
    id: uuid.UUID
    # The contract types these as plain strings (optional), so null is omitted.
    device_name: str | None = Field(default=None, exclude_if=_omit_none)
    user_agent: str | None = Field(default=None, exclude_if=_omit_none)
    ip: str | None = Field(default=None, exclude_if=_omit_none)
    created_at: datetime
    last_used_at: datetime
    current: bool = Field(default=False)


class SessionList(BaseModel):
    items: list[SessionOut]
