"""Event feed producers: ``record_event`` is the only way rows enter ``events``.

The payload is filtered through a whitelist of keys and a value check, so a caller cannot leak
secrets, phone numbers, e-mail addresses or message/transcript text into the feed by accident.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.models import Event
from app.models.events import EVENT_SOURCES

# Keys a payload may carry. Anything else (bodies, transcripts, names, tokens...) is dropped.
PAYLOAD_KEYS = frozenset(
    {
        "action",
        "code",
        "count",
        "deleted",
        "error_code",
        "error_type",
        "event",
        "full_scan",
        "mapped",
        "op",
        "outcome",
        "plane_issue_id",
        "project_id",
        "projects",
        "related_id",
        "sequence_id",
        "state_group",
        "status",
        "tool",
        "upserted",
        "voice_id",
        "work_item_id",
    }
)

_EMAIL = re.compile(r"[^@\s]+@[^@\s]+")
_PHONE = re.compile(r"\+?\d[\d\s().-]{7,}\d")
_MAX_STR = 120
_MAX_SUMMARY = 300


def _clean_value(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, str):
        try:
            return str(uuid.UUID(value))  # ids are fine (and would trip the phone check)
        except ValueError:
            pass
        if len(value) > _MAX_STR or _EMAIL.search(value) or _PHONE.search(value):
            return None
        return value
    return None  # nested structures never enter the feed


def clean_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (payload or {}).items():
        if key in PAYLOAD_KEYS:
            cleaned = _clean_value(value)
            if cleaned is not None:
                out[key] = cleaned
    return out


def record_event(
    db: AsyncSession | Session,
    space_id: uuid.UUID,
    source: str,
    type: str,  # noqa: A002 - column name
    summary: str,
    payload: dict[str, Any] | None = None,
) -> Event:
    """Add an event to the caller's transaction (it commits or rolls back with it).

    Synchronous on purpose: it only does ``session.add``, so it also works from code that has
    just rolled back and from the sync side of an ORM object (``object_session``).
    """
    if source not in EVENT_SOURCES:
        raise ValueError(f"unknown event source {source!r}")
    if _EMAIL.search(summary) or _PHONE.search(summary):
        summary = "(redacted)"
    event = Event(
        space_id=space_id,
        source=source,
        type=type[:60],
        summary=summary[:_MAX_SUMMARY],
        payload=clean_payload(payload),
    )
    db.add(event)
    return event


__all__ = ["PAYLOAD_KEYS", "clean_payload", "record_event"]
