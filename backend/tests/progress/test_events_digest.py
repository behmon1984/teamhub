"""Events feed (producers, whitelist, access) and digest week selection."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from media_helpers import sql, upload_voice, wav_bytes
from plane_helpers import deleted_payload, issue_payload
from plane_world import PlaneWorld
from sqlalchemy import select

from app.events import PAYLOAD_KEYS, clean_payload, record_event
from app.media import stt
from app.models import Event
from app.plane_sync.reconcile import reconcile_space
from app.progress import service

from .prog_helpers import NOW, WEEK_START, seed_issue


@pytest.fixture
def fixed_now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "utcnow", lambda: NOW)


async def _feed(pw: PlaneWorld, who: dict[str, str], space: str | None = None, **q: Any) -> Any:
    r = await pw.world.call("GET", f"/v1/spaces/{space or pw.world.space_a}/events", who, params=q)
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------------- whitelist


def test_clean_payload_drops_unknown_keys_and_pii() -> None:
    out = clean_payload(
        {
            "project_id": uuid.UUID(int=1),
            "voice_id": "v-1",
            "code": "stt_timeout",
            "body": "secret message text",
            "transcript": "hello",
            "phone": "09121000001",
            "email": "a@example.com",
            "token": "tok",
            "error_type": "user@example.com",  # allowed key, but the value is an e-mail
            "op": "+98 912 100 0001",  # allowed key, but the value is a phone number
            "projects": {"nested": 1},
            "count": 3,
            "full_scan": True,
        }
    )
    assert out == {
        "project_id": str(uuid.UUID(int=1)),
        "voice_id": "v-1",
        "code": "stt_timeout",
        "count": 3,
        "full_scan": True,
    }
    assert set(out) <= PAYLOAD_KEYS


async def test_record_event_redacts_summary_and_rejects_unknown_source(pw: PlaneWorld) -> None:
    async with pw.sessionmaker() as db:
        ev = record_event(
            db, uuid.UUID(pw.world.space_a), "system", "t", "call 09121000001 or a@example.com", {}
        )
        assert ev.summary == "(redacted)"
        with pytest.raises(ValueError, match="unknown event source"):
            record_event(db, uuid.UUID(pw.world.space_a), "email", "t", "x")


# ------------------------------------------------------------------------- producers


async def test_webhook_processing_records_event(pw: PlaneWorld) -> None:
    w = pw.world
    done = {"id": str(uuid.uuid4()), "name": "Done", "group": "completed"}
    todo = {"id": str(uuid.uuid4()), "name": "Todo", "group": "unstarted"}
    bug = [{"id": str(uuid.uuid4()), "name": "Bug"}]
    issue_id = str(uuid.uuid4())
    for state in (todo, done):
        payload = issue_payload(
            pw.plane_project_a,
            issue_id=issue_id,
            name="Secret title must stay out",
            state=state,
            labels=bug,
            updated=datetime.now(UTC),
        )
        assert (await pw.post_webhook(w.space_a, payload)).status_code == 200
    feed = await _feed(pw, w.a2, source="plane_webhook")
    summaries = [e["summary"] for e in feed["items"]]
    assert summaries[0] == "Bug OPEN-A-7 moved to Done"
    assert all(
        e["source"] == "plane_webhook" and e["type"] == "issue.update" for e in feed["items"]
    )
    first = feed["items"][0]
    assert first["payload"]["state_group"] == "completed"
    assert first["payload"]["plane_issue_id"] == issue_id
    assert "Secret title" not in json.dumps(feed)
    # the completion time was recorded for progress
    async with pw.sessionmaker() as db:
        from app.models import IssueCache

        row = await db.get(IssueCache, (uuid.UUID(w.space_a), issue_id))
        assert row is not None and row.completed_at is not None
    # delete event
    assert (await pw.post_webhook(w.space_a, deleted_payload(issue_id))).status_code == 200
    feed = await _feed(pw, w.a2, source="plane_webhook")
    assert feed["items"][0]["summary"] == "Task deleted in Plane"


async def test_reopen_clears_completed_at(pw: PlaneWorld) -> None:
    w = pw.world
    issue_id = str(uuid.uuid4())
    states = [
        {"id": str(uuid.uuid4()), "name": "Done", "group": "completed"},
        {"id": str(uuid.uuid4()), "name": "Todo", "group": "unstarted"},
    ]
    t0 = datetime.now(UTC)
    for i, state in enumerate(states):
        payload = issue_payload(
            pw.plane_project_a, issue_id=issue_id, state=state, updated=t0 + timedelta(seconds=i)
        )
        assert (await pw.post_webhook(w.space_a, payload)).status_code == 200
        rows = await sql(
            w.db_url, "SELECT completed_at FROM issue_cache WHERE plane_issue_id = :i", i=issue_id
        )
        assert (rows[0][0] is not None) == (i == 0)


async def test_reconcile_records_event_and_caches_cycles(pw: PlaneWorld) -> None:
    w = pw.world
    cycle_id = str(uuid.uuid4())
    pw.plane.cycles[pw.plane_project_a] = [
        {
            "id": cycle_id,
            "name": "Sprint 1",
            "start_date": "2026-11-15T00:00:00Z",
            "end_date": "2026-11-29T00:00:00Z",
        }
    ]
    res = await reconcile_space(pw.sessionmaker, pw.env, uuid.UUID(w.space_a))
    assert res.error is None
    rows = await sql(w.db_url, "SELECT name, start_date, end_date FROM cycle_cache")
    assert [(r[0], str(r[1]), str(r[2])) for r in rows] == [
        ("Sprint 1", "2026-11-15", "2026-11-29")
    ]
    feed = await _feed(pw, w.a2, source="reconcile")
    assert feed["items"][0]["type"] == "reconcile.completed"
    assert feed["items"][0]["payload"]["projects"] == 1
    # a failing run is recorded with the error class only
    pw.plane.fail_status = 500
    res = await reconcile_space(pw.sessionmaker, pw.env, uuid.UUID(w.space_a))
    assert res.error
    feed = await _feed(pw, w.a2, source="reconcile")
    assert feed["items"][0]["type"] == "reconcile.failed"
    assert "error_type" in feed["items"][0]["payload"]


async def test_stt_failure_records_event_without_text(pw: PlaneWorld) -> None:
    w = pw.world
    r = await upload_voice(w.client, w.a2, wav_bytes(), space_id=w.space_a)
    assert r.status_code == 202
    vid = r.json()["id"]
    await sql(
        w.db_url,
        "UPDATE voice_notes SET deadline_at = now() - interval '1 second' WHERE id = :v",
        v=vid,
    )
    async with pw.sessionmaker() as db:
        failed = await stt.expire_overdue(db, datetime.now(UTC))
    assert [str(v.id) for v in failed] == [vid]
    feed = await _feed(pw, w.a2, source="stt")
    (ev,) = feed["items"]
    assert ev["type"] == "stt.failed"
    assert ev["payload"] == {"voice_id": vid, "code": "stt_timeout"}
    assert ev["summary"] == "Voice transcription failed (stt_timeout)"


async def test_work_item_plane_failure_records_event(pw: PlaneWorld) -> None:
    w = pw.world
    pw.plane.fail_writes[("POST", "work-items")] = 503
    r = await w.call(
        "POST", f"/v1/projects/{w.proj_a}/bug-reports", w.a2, json={"title": "Crash on save"}
    )
    assert r.status_code == 502, r.text
    feed = await _feed(pw, w.a2, source="system")
    (ev,) = feed["items"]
    assert ev["type"] == "plane.write_failed"
    assert ev["payload"]["op"] == "create_item" and ev["payload"]["code"] == "plane_unavailable"
    assert ev["payload"]["project_id"] == w.proj_a
    assert "Crash on save" not in json.dumps(feed)
    # nothing half-done was persisted
    assert await sql(w.db_url, "SELECT 1 FROM work_items") == []


async def test_relation_removed_locally_records_event(pw: PlaneWorld) -> None:
    w = pw.world
    one = (
        await pw.world.call(
            "POST", f"/v1/projects/{w.proj_a}/bug-reports", w.a2, json={"title": "One"}
        )
    ).json()
    two = (
        await pw.world.call(
            "POST", f"/v1/projects/{w.proj_a}/bug-reports", w.a2, json={"title": "Two"}
        )
    ).json()
    r = await w.call(
        "POST",
        f"/v1/work-items/{one['id']}/relations",
        w.a2,
        json={"type": "blocked_by", "work_item_id": two["id"]},
    )
    assert r.status_code in (200, 201, 204), r.text
    r = await w.call("DELETE", f"/v1/work-items/{one['id']}/relations/{two['id']}", w.a2)
    assert r.status_code == 204, r.text
    feed = await _feed(pw, w.a2, source="system")
    assert feed["items"][0]["type"] == "relation.removed_local_only"
    assert feed["items"][0]["payload"]["related_id"] == two["id"]


# --------------------------------------------------------------------------- feed API


async def test_feed_is_space_scoped_paginated_and_filterable(pw: PlaneWorld) -> None:
    w = pw.world
    async with pw.sessionmaker() as db:
        base = datetime(2026, 11, 1, tzinfo=UTC)
        for i in range(5):
            ev = record_event(
                db, uuid.UUID(w.space_a), "mcp", "mcp.call", f"call {i}", {"tool": "t"}
            )
            ev.created_at = base + timedelta(minutes=i)
        other = record_event(db, uuid.UUID(w.space_b), "mcp", "mcp.call", "other space", {})
        other.created_at = base
        record_event(db, uuid.UUID(w.space_a), "system", "x", "sys", {}).created_at = base
        await db.commit()
    page1 = await _feed(pw, w.a2, source="mcp", limit=2)
    assert [e["summary"] for e in page1["items"]] == ["call 4", "call 3"]
    assert page1["next_cursor"]
    page2 = await _feed(pw, w.a2, source="mcp", limit=2, cursor=page1["next_cursor"])
    assert [e["summary"] for e in page2["items"]] == ["call 2", "call 1"]
    page3 = await _feed(pw, w.a2, source="mcp", limit=2, cursor=page2["next_cursor"])
    assert [e["summary"] for e in page3["items"]] == ["call 0"] and page3["next_cursor"] is None
    assert "other space" not in json.dumps(await _feed(pw, w.a2, limit=100))
    assert [e["summary"] for e in (await _feed(pw, w.b1, space=w.space_b))["items"]] == [
        "other space"
    ]
    r = await w.call("GET", f"/v1/spaces/{w.space_a}/events", w.a2, params={"source": "email"})
    assert r.status_code in (400, 422)


async def test_viewer_cannot_read_events_or_digest(pw: PlaneWorld) -> None:
    w = pw.world
    for url in (f"/v1/spaces/{w.space_a}/events", f"/v1/spaces/{w.space_a}/digest"):
        r = await w.call("GET", url, w.a3)
        assert r.status_code == 403 and r.json()["code"] == "forbidden_role"


# --------------------------------------------------------------------------- digest


async def test_digest_defaults_to_last_complete_week(pw: PlaneWorld, fixed_now: None) -> None:
    w = pw.world
    p = w.proj_a
    last_week = WEEK_START - timedelta(days=2)  # inside Mon 2026-11-09 .. Sun 2026-11-15 Tehran
    in_item = await seed_issue(
        pw, p, "[FE] Finished last week", group="completed", labels=("Feature",),
        completed_at=last_week, created_at=last_week - timedelta(days=1),
    )  # fmt: skip
    await seed_issue(pw, p, "Finished this week", group="completed", completed_at=NOW)
    opened = await seed_issue(
        pw, p, "Opened last week", group="started", created_at=last_week,
        due=datetime(2026, 11, 10).date(),
    )  # fmt: skip
    await seed_issue(
        pw, w.proj_a_hidden, "hidden finished", group="completed", completed_at=last_week
    )

    r = await w.call("GET", f"/v1/spaces/{w.space_a}/digest", w.a2)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["week_of"] == "2026-11-09" and body["space_id"] == w.space_a
    assert [e["project"]["id"] for e in body["projects"]] == [w.proj_a]  # hidden excluded
    entry = body["projects"][0]
    assert [i["work_item_id"] for i in entry["completed"]] == [str(in_item)]
    assert entry["completed"][0]["plain_summary"] == "Finished last week"
    assert {i["id"] for i in entry["opened"]} == {str(in_item), str(opened)}
    assert [i["id"] for i in entry["overdue"]] == [str(opened)]
    assert entry["progress"]["project_id"] == p and entry["progress"]["total"] == 3
    assert body["kpis"]["done_this_week"] == 1 and body["kpis"]["overdue"] == 1

    # explicit week: this week has exactly the one item completed now
    r = await w.call(
        "GET", f"/v1/spaces/{w.space_a}/digest", w.a2, params={"week_of": "2026-11-16"}
    )
    body = r.json()
    assert body["week_of"] == "2026-11-16"
    assert [i["title"] for i in body["projects"][0]["completed"]] == ["Finished this week"]
    # the member with access to the hidden project sees it
    r = await w.call("GET", f"/v1/spaces/{w.space_a}/digest", w.a1)
    assert {e["project"]["id"] for e in r.json()["projects"]} == {p, w.proj_a_hidden}


async def test_digest_rejects_non_monday(pw: PlaneWorld, fixed_now: None) -> None:
    r = await pw.world.call(
        "GET",
        f"/v1/spaces/{pw.world.space_a}/digest",
        pw.world.a2,
        params={"week_of": "2026-11-17"},
    )
    assert r.status_code == 400 and r.json()["code"] == "validation_error"


async def test_events_rows_are_stored_per_space(pw: PlaneWorld) -> None:
    async with pw.sessionmaker() as db:
        record_event(db, uuid.UUID(pw.world.space_a), "system", "x", "s", {"op": "o"})
        await db.commit()
        rows = list(await db.scalars(select(Event)))
    assert len(rows) == 1 and str(rows[0].space_id) == pw.world.space_a
