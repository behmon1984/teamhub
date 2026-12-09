"""The login identifier of a request: a phone number or an email address."""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import ColumnElement, func
from sqlalchemy.orm import InstrumentedAttribute

from app.auth.email import mask_email
from app.auth.phone import mask_phone
from app.config import AuthMethodName


@dataclass(frozen=True)
class Identifier:
    """``value`` is already normalised. It is kept out of repr() so it cannot reach logs."""

    kind: AuthMethodName
    value: str = field(repr=False)

    @classmethod
    def of(cls, *, phone: str | None, email: str | None) -> Identifier:
        if phone is not None and email is None:
            return cls("phone", phone)
        if email is not None and phone is None:
            return cls("email", email)
        raise ValueError("exactly one of phone or email is required")

    @property
    def log_extra(self) -> dict[str, str]:
        mask = mask_phone if self.kind == "phone" else mask_email
        return {self.kind: mask(self.value)}

    def matches(
        self,
        phone: InstrumentedAttribute[str | None],
        email: InstrumentedAttribute[str | None],
    ) -> ColumnElement[bool]:
        """WHERE clause for a table with both columns (emails compare case-insensitively)."""
        if self.kind == "phone":
            return phone == self.value
        return func.lower(email) == self.value
