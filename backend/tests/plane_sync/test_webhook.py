from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from plane_helpers import SECRET, SENTINELS, deleted_payload, issue_payload, sign
from plane_world import SECRET_B, PlaneWorld
from sqlalchemy import func, select
from tenancy_helpers import strip_volatile

from app.models import IssueCache, PlaneEvent
from app.plane_sync.events import process_event_by_id


async def _cache(pw: PlaneWorld) -> list[IssueCache]:
    async with pw.sessionmaker() as db:
        return list(await db.scalars(select(IssueCache).order_by(IssueCache.name)))


async def _event_count(pw: PlaneWorld) -> int:
    async with pw.sessionmaker() as db:
        return await db.scalar(select(func.count()).select_from(PlaneEvent)) or 0


async def test_webhook_e2e_signed_payload_to_cache(
    linked: PlaneWorld, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    pw = linked
    issue_id = str(uuid.uuid4())
    payload = issue_payload(
        pw.plane_project_a,
        issue_id=issue_id,
        state={"id": str(uuid.uuid4()), "name": "In progress", "group": "started"},
        labels=[{"id": str(uuid.uuid4()), "name": "Bug"}],
        assignees=[{"id": "11111111-1111-1111-1111-111111111111"}],
    )
    r = await pw.post_webhook(pw.world.space_a, payload)
    assert r.status_code == 200
    rows = await _cache(pw)
    assert len(rows) == 1
    row = rows[0]
    assert row.plane_issue_id == issue_id
    assert str(row.space_id) == pw.world.space_a
    assert str(row.project_id) == pw.world.proj_a
    assert (row.name, row.state_name, row.state_group) == ("Fix login", "In progress", "started")
    assert row.label_names == ["Bug"]
    assert row.plane_assignee_ids == ["11111111-1111-1111-1111-111111111111"]
    assert row.priority == "high" and str(row.due_date) == "2026-12-01"
    async with pw.sessionmaker() as db:
        ev = await db.scalar(select(PlaneEvent))
        assert ev is not None and ev.processed_at is not None and ev.error is None
        assert (ev.event, ev.action, ev.plane_id) == ("issue", "update", issue_id)
    assert not [r for r in pw.plane.requests]  # names were inline: Plane was not called
    for s in SENTINELS:
        assert s not in caplog.text


async def test_webhook_resolves_state_and_label_names_via_plane(linked: PlaneWorld) -> None:
    pw = linked
    pid = pw.plane_project_a
    pw.plane.labels[pid].append({"id": "22222222-2222-2222-2222-222222222222", "name": "Feature"})
    state = pw.plane.states[pid][1]
    payload = issue_payload(pid, state=state["id"], labels=["22222222-2222-2222-2222-222222222222"])
    assert (await pw.post_webhook(pw.world.space_a, payload)).status_code == 200
    (row,) = await _cache(pw)
    assert (row.state_name, row.state_group) == ("Done", "completed")
    assert row.label_names == ["Feature"]


async def test_created_spelling_and_event_processed_synchronously(linked: PlaneWorld) -> None:
    pw = linked
    payload = issue_payload(
        pw.plane_project_a, action="create", state={"id": "s", "name": "T", "group": "unstarted"}
    )
    body, headers = sign(SECRET, payload)
    r = await pw.client.post(f"/webhooks/plane/{pw.world.space_a}", content=body, headers=headers)
    assert r.status_code == 200
    async with pw.sessionmaker() as db:
        ev = await db.scalar(select(PlaneEvent))
        assert ev is not None
        eid = ev.id
        ev.processed_at = None  # simulate "stored but not yet processed"
        await db.commit()
    await process_event_by_id(pw.sessionmaker, pw.env, eid)
    async with pw.sessionmaker() as db:
        ev2 = await db.get(PlaneEvent, eid)
        assert ev2 is not None and ev2.processed_at is not None


async def test_identical_404_for_bad_signature_unknown_unlinked_missing_and_bad_uuid(
    linked: PlaneWorld,
) -> None:
    pw = linked
    payload = issue_payload(pw.plane_project_a)
    good_body, good_headers = sign(SECRET, payload)
    bad_body, bad_headers = sign("wrong-secret", payload)
    # a third space exists but has no Plane link
    unlinked = (await pw.world.admin_ok("POST", "/v1/admin/spaces", 201, json={"name": "Space C"}))[
        "id"
    ]
    cases = {
        "bad_signature": (pw.world.space_a, bad_body, bad_headers),
        "missing_signature": (pw.world.space_a, good_body, {"Content-Type": "application/json"}),
        "unknown_space": (str(uuid.uuid4()), good_body, good_headers),
        "unlinked_space": (unlinked, good_body, good_headers),
        "not_a_uuid": ("not-a-uuid", good_body, good_headers),
        "wrong_space_same_secret_family": (pw.world.space_b, good_body, good_headers),
    }
    seen: dict[str, tuple[int, str, bytes, str | None]] = {}
    for name, (space, body, headers) in cases.items():
        r = await pw.client.post(f"/webhooks/plane/{space}", content=body, headers=headers)
        parsed = strip_volatile(r.json())
        seen[name] = (
            r.status_code,
            r.headers["content-type"],
            json.dumps(parsed, sort_keys=True).encode(),
            None,
        )
    assert {v[0] for v in seen.values()} == {404}
    assert len({v[1:] for v in seen.values()}) == 1, seen  # byte-identical body + media type
    assert await _event_count(pw) == 0
    assert await _cache(pw) == []


async def test_cross_space_signature_rejected(linked: PlaneWorld) -> None:
    pw = linked
    payload = issue_payload(pw.plane_project_a)
    # signed with space A's secret, posted to space B's URL
    r = await pw.post_webhook(pw.world.space_b, payload, SECRET)
    assert r.status_code == 404
    # and B's own secret works only on B
    assert (await pw.post_webhook(pw.world.space_a, payload, SECRET_B)).status_code == 404
    assert await _event_count(pw) == 0
    # B's secret on B is accepted but the project belongs to space A -> ignored for B
    assert (await pw.post_webhook(pw.world.space_b, payload, SECRET_B)).status_code == 200
    assert await _cache(pw) == []


async def test_duplicate_delivery_is_idempotent(linked: PlaneWorld) -> None:
    pw = linked
    payload = issue_payload(
        pw.plane_project_a, state={"id": "s", "name": "T", "group": "unstarted"}
    )
    body, headers = sign(SECRET, payload)
    url = f"/webhooks/plane/{pw.world.space_a}"
    assert (await pw.client.post(url, content=body, headers=headers)).status_code == 200
    assert (await pw.client.post(url, content=body, headers=headers)).status_code == 200
    assert await _event_count(pw) == 1
    assert len(await _cache(pw)) == 1


async def test_oversize_body_413(linked: PlaneWorld) -> None:
    pw = linked
    big = json.dumps({"event": "issue", "pad": "x" * 1_100_000}).encode()
    _, headers = sign(SECRET, {"a": 1})
    r = await pw.client.post(f"/webhooks/plane/{pw.world.space_a}", content=big, headers=headers)
    assert r.status_code == 413
    assert r.json()["code"] == "payload_too_large"
    # exactly at the limit is still read (then fails the signature -> 404, not 413)
    r2 = await pw.client.post(
        f"/webhooks/plane/{pw.world.space_a}", content=b"x" * 1_048_576, headers=headers
    )
    assert r2.status_code == 404


async def test_issue_from_unmapped_plane_project_is_ignored(linked: PlaneWorld) -> None:
    pw = linked
    other_project = str(uuid.uuid4())
    r = await pw.post_webhook(
        pw.world.space_a,
        issue_payload(other_project, state={"id": "s", "name": "T", "group": "unstarted"}),
    )
    assert r.status_code == 200
    assert await _cache(pw) == []
    async with pw.sessionmaker() as db:
        ev = await db.scalar(select(PlaneEvent))
        assert ev is not None and ev.processed_at is not None and ev.error is None


async def test_delete_and_stale_update(linked: PlaneWorld) -> None:
    pw = linked
    issue_id = str(uuid.uuid4())
    state = {"id": "s", "name": "T", "group": "unstarted"}
    now = datetime.now(UTC)
    newer = issue_payload(
        pw.plane_project_a, issue_id=issue_id, name="new", state=state, updated=now
    )
    older = issue_payload(
        pw.plane_project_a,
        issue_id=issue_id,
        name="old",
        state=state,
        updated=now - timedelta(hours=1),
    )
    await pw.post_webhook(pw.world.space_a, newer)
    await pw.post_webhook(pw.world.space_a, older)  # late, out-of-order delivery
    assert [r.name for r in await _cache(pw)] == ["new"]
    assert (await pw.post_webhook(pw.world.space_a, deleted_payload(issue_id))).status_code == 200
    assert await _cache(pw) == []


async def test_webhook_updates_last_webhook_at_and_health(linked: PlaneWorld) -> None:
    pw = linked
    r = await pw.post_webhook(pw.world.space_a, issue_payload(pw.plane_project_a))
    assert r.status_code == 200
    status = await pw.world.admin_ok("GET", f"/v1/admin/spaces/{pw.world.space_a}/plane-link", 200)
    assert status["last_webhook_at"] is not None and status["healthy"] is True


async def test_webhook_rate_limit_answers_like_unknown_space(make_plane_world) -> None:  # type: ignore[no-untyped-def]
    from plane_world import link

    async with make_plane_world(plane_webhook_rate_per_minute=2) as pw:
        await link(pw, pw.world.space_a)
        payload = issue_payload(pw.plane_project_a, state={"id": "s", "name": "T", "group": "x"})
        codes = [(await pw.post_webhook(pw.world.space_a, payload)).status_code for _ in range(4)]
        assert codes == [200, 200, 404, 404]
        unknown = await pw.post_webhook(str(uuid.uuid4()), payload)
        limited = await pw.post_webhook(pw.world.space_a, payload)
        assert strip_volatile(unknown.json()) == strip_volatile(limited.json())


async def test_bad_json_after_valid_signature_is_400(linked: PlaneWorld) -> None:
    pw = linked
    import hashlib
    import hmac

    body = b"not json"
    sig = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    r = await pw.client.post(
        f"/webhooks/plane/{pw.world.space_a}", content=body, headers={"X-Plane-Signature": sig}
    )
    assert r.status_code == 400


async def test_stored_secrets_are_encrypted_and_not_in_responses(linked: PlaneWorld) -> None:
    pw = linked
    from app.models import PlaneLink

    async with pw.sessionmaker() as db:
        link = await db.get(PlaneLink, uuid.UUID(pw.world.space_a))
        assert link is not None
        for blob in (link.api_key_enc, link.webhook_secret_enc):
            assert SECRET.encode() not in blob and pw.plane.api_key.encode() not in blob
    r = await pw.world.call(
        "GET", f"/v1/admin/spaces/{pw.world.space_a}/plane-link", pw.world.admin
    )
    body: Any = r.json()
    assert set(body) <= {
        "linked",
        "healthy",
        "workspace_slug",
        "webhook_url",
        "last_webhook_at",
        "last_reconcile_at",
    }
    for s in SENTINELS:
        assert s not in r.text
