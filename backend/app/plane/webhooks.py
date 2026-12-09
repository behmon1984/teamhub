"""Plane webhook helpers: signature verification and typed event parsing.

Plane's construction (bgtasks/webhook_task.py, ``webhook_send_task``)::

    hmac.new(webhook.secret_key.encode("utf-8"),
             json.dumps(payload).encode("utf-8"),
             hashlib.sha256).hexdigest()          # sent as header ``X-Plane-Signature``

i.e. bare lowercase hex, no ``sha256=`` prefix, no timestamp (so no replay protection).
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.plane.errors import PlaneResponseError
from app.plane.models import Comment, PlaneUser, WorkItem

SIGNATURE_HEADER = "X-Plane-Signature"
EVENT_HEADER = "X-Plane-Event"
DELIVERY_HEADER = "X-Plane-Delivery"

Action = Literal["create", "update", "delete"]
_ACTION_ALIASES: dict[Any, str] = {"created": "create", "updated": "update", "deleted": "delete"}


def _digest(secret: bytes, body: bytes) -> str:
    return hmac.new(secret, body, hashlib.sha256).hexdigest()


def verify_signature(secret: bytes, body: bytes, header_value: str) -> bool:
    """Constant-time check of ``X-Plane-Signature`` against the raw request body.

    The raw body is tried first. As a fallback the body is re-serialised with Python's default
    ``json.dumps`` (what Plane signs), which tolerates a proxy re-formatting whitespace but never
    accepts a body whose content differs from what was signed.
    """
    if not secret or not header_value:
        return False
    candidate = header_value.strip().lower().encode("ascii", errors="replace")
    if hmac.compare_digest(_digest(secret, body).encode("ascii"), candidate):
        return True
    try:
        canonical = json.dumps(json.loads(body)).encode("utf-8")
    except ValueError:
        return False
    return hmac.compare_digest(_digest(secret, canonical).encode("ascii"), candidate)


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class Activity(_Model):
    field: str | None = None
    old_value: Any = None
    new_value: Any = None
    old_identifier: str | None = None
    new_identifier: str | None = None
    actor: PlaneUser | None = None


class _EventBase(_Model):
    action: Action
    webhook_id: UUID | None = None
    workspace_id: UUID | None = None
    workspace_slug: str | None = None
    activity: Activity | None = None


class DeletedRef(_Model):
    id: UUID


class IssueCommentData(Comment):
    """Webhook comments carry extra serializer fields; reuse the REST model."""

    is_member: bool | None = None


class IssueEvent(_EventBase):
    event: Literal["issue"]
    data: WorkItem


class IssueCommentEvent(_EventBase):
    event: Literal["issue_comment"]
    data: IssueCommentData


class DeletedEvent(_EventBase):
    """Any ``delete`` action: Plane sends only ``{"id": ...}`` as data."""

    event: str
    action: Literal["delete"]
    data: DeletedRef


class GenericEvent(_EventBase):
    """project / cycle / module / cycle_issue / module_issue / intake_issue ... (untyped data)."""

    event: str
    data: dict[str, Any] = Field(default_factory=dict)


PlaneEvent = IssueEvent | IssueCommentEvent | DeletedEvent | GenericEvent


def parse_event(body: bytes | str) -> PlaneEvent:
    """Parse a webhook body. Call only after ``verify_signature`` succeeded."""
    try:
        raw = json.loads(body)
    except ValueError:
        raise PlaneResponseError("Webhook body is not valid JSON") from None
    if not isinstance(raw, dict):
        raise PlaneResponseError("Webhook body is not a JSON object")
    event = raw.get("event")
    # Plane emits both "create" (HTTP-verb map) and "created" (model_activity/webhook_activity).
    raw["action"] = _ACTION_ALIASES.get(raw.get("action"), raw.get("action"))
    action = raw["action"]
    model: type[_EventBase]
    if action == "delete":
        model = DeletedEvent
    elif event == "issue":
        model = IssueEvent
    elif event == "issue_comment":
        model = IssueCommentEvent
    else:
        model = GenericEvent
    try:
        parsed = model.model_validate(raw)
    except ValidationError as exc:
        raise PlaneResponseError(
            f"Unexpected webhook shape for event={event!r} ({exc.error_count()} errors)"
        ) from None
    return parsed


__all__ = [
    "DELIVERY_HEADER",
    "EVENT_HEADER",
    "SIGNATURE_HEADER",
    "Activity",
    "DeletedEvent",
    "DeletedRef",
    "GenericEvent",
    "IssueCommentEvent",
    "IssueEvent",
    "PlaneEvent",
    "parse_event",
    "verify_signature",
]
