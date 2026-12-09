from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any
from uuid import uuid4

import pytest

from app.plane.errors import PlaneResponseError
from app.plane.webhooks import (
    DeletedEvent,
    GenericEvent,
    IssueCommentEvent,
    IssueEvent,
    parse_event,
    verify_signature,
)

SECRET = b"whsec_test_secret"


def plane_sign(secret: bytes, payload: dict[str, Any]) -> tuple[bytes, str]:
    """Exactly what bgtasks/webhook_task.py does, then ``requests(json=payload)`` serialises."""
    signature = hmac.new(secret, json.dumps(payload).encode("utf-8"), hashlib.sha256).hexdigest()
    body = json.dumps(payload).encode("utf-8")
    return body, signature


def envelope(event: str, action: str, data: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "event": event,
        "action": action,
        "webhook_id": str(uuid4()),
        "workspace_id": str(uuid4()),
        "workspace_slug": "acme",
        "data": data,
        "activity": {
            "field": extra.get("field"),
            "new_value": extra.get("new_value"),
            "old_value": extra.get("old_value"),
            "actor": {"id": str(uuid4()), "display_name": "Ann"},
            "old_identifier": None,
            "new_identifier": None,
        },
    }


ISSUE = {"id": str(uuid4()), "name": "Fix «bug» – ü", "priority": "high", "state": str(uuid4())}


def test_signature_valid() -> None:
    body, sig = plane_sign(SECRET, envelope("issue", "create", ISSUE))
    assert verify_signature(SECRET, body, sig)
    assert verify_signature(SECRET, body, sig.upper())  # hex case-insensitive


def test_signature_wrong_secret_and_garbage() -> None:
    body, sig = plane_sign(SECRET, envelope("issue", "create", ISSUE))
    assert not verify_signature(b"other", body, sig)
    assert not verify_signature(SECRET, body, "")
    assert not verify_signature(SECRET, body, "deadbeef")
    assert not verify_signature(b"", body, sig)
    assert not verify_signature(SECRET, body, "sha256=" + sig)  # Plane sends bare hex


def test_signature_tampered_body() -> None:
    body, sig = plane_sign(SECRET, envelope("issue", "update", ISSUE, field="priority"))
    assert not verify_signature(SECRET, body.replace(b"high", b"urgent"), sig)
    assert not verify_signature(SECRET, body + b" ", sig + "0")


def test_signature_non_ascii_payload_and_reformatted_whitespace() -> None:
    payload = envelope("issue", "create", ISSUE)
    body, sig = plane_sign(SECRET, payload)
    assert b"\\u" in body  # ensure_ascii escaping is what Plane signs
    compact = json.dumps(json.loads(body), separators=(",", ":")).encode()
    assert verify_signature(SECRET, compact, sig)  # proxy re-formatted whitespace
    assert not verify_signature(SECRET, compact.replace(b"high", b"low"), sig)


def test_parse_issue_created_and_updated() -> None:
    body, _ = plane_sign(SECRET, envelope("issue", "create", ISSUE))
    event = parse_event(body)
    assert isinstance(event, IssueEvent)
    assert event.action == "create" and event.data.name == ISSUE["name"]
    assert event.activity is not None and event.activity.actor is not None

    body, _ = plane_sign(
        SECRET,
        envelope("issue", "update", ISSUE, field="priority", old_value="low", new_value="high"),
    )
    updated = parse_event(body)
    assert isinstance(updated, IssueEvent)
    assert updated.action == "update"
    assert updated.activity is not None
    assert (updated.activity.field, updated.activity.new_value) == ("priority", "high")


def test_parse_normalises_past_tense_actions() -> None:
    # model_activity/webhook_activity pass "created"/"updated"/"deleted" straight through.
    body, _ = plane_sign(SECRET, envelope("issue", "created", ISSUE))
    created = parse_event(body)
    assert isinstance(created, IssueEvent) and created.action == "create"
    body, _ = plane_sign(SECRET, envelope("project", "deleted", {"id": str(uuid4())}))
    deleted = parse_event(body)
    assert isinstance(deleted, DeletedEvent) and deleted.action == "delete"


def test_parse_issue_deleted() -> None:
    iid = str(uuid4())
    body, _ = plane_sign(SECRET, envelope("issue", "delete", {"id": iid}))
    event = parse_event(body)
    assert isinstance(event, DeletedEvent)
    assert str(event.data.id) == iid and event.event == "issue"


def test_parse_issue_comment() -> None:
    comment = {
        "id": str(uuid4()),
        "issue": str(uuid4()),
        "comment_html": "<p>hi</p>",
        "is_member": True,
        "access": "INTERNAL",
    }
    body, _ = plane_sign(SECRET, envelope("issue_comment", "create", comment))
    event = parse_event(body)
    assert isinstance(event, IssueCommentEvent)
    assert event.data.comment_html == "<p>hi</p>" and event.data.is_member


def test_parse_other_events_are_generic() -> None:
    body, _ = plane_sign(SECRET, envelope("cycle", "update", {"id": str(uuid4()), "name": "S1"}))
    event = parse_event(body)
    assert isinstance(event, GenericEvent) and event.data["name"] == "S1"


@pytest.mark.parametrize(
    "bad", [b"not json", b"[1,2]", b'{"event":"issue","action":"create","data":{}}']
)
def test_parse_rejects_malformed(bad: bytes) -> None:
    with pytest.raises(PlaneResponseError):
        parse_event(bad)
