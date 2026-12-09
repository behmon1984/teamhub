from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from plane_helpers import SECRET, SENTINELS, SLUG, issue_payload
from plane_world import PlaneWorld
from sqlalchemy import select, update

from app.models import IssueCache, PlaneLink, User, UserPlaneMap
from app.plane_sync import (
    ensure_member_label,
    get_client_for_space,
    reconcile_space,
    refresh_issue,
    sync_health,
)
from app.plane_sync.reconcile import OVERLAP
from app.plane_sync.service import PlaneNotLinked

NOW = datetime.now(UTC)


async def _ids(pw: PlaneWorld) -> set[str]:
    async with pw.sessionmaker() as db:
        return {r.name for r in await db.scalars(select(IssueCache))}


async def _link_row(pw: PlaneWorld) -> PlaneLink:
    async with pw.sessionmaker() as db:
        row = await db.get(PlaneLink, uuid.UUID(pw.world.space_a))
        assert row is not None
        return row


async def _set_last_reconcile(pw: PlaneWorld, when: datetime | None) -> None:
    async with pw.sessionmaker() as db:
        await db.execute(
            update(PlaneLink)
            .where(PlaneLink.space_id == uuid.UUID(pw.world.space_a))
            .values(last_reconcile_at=when)
        )
        await db.commit()


def _reconcile(pw: PlaneWorld, **kw: bool):  # type: ignore[no-untyped-def]
    return reconcile_space(pw.sessionmaker, pw.env, uuid.UUID(pw.world.space_a), **kw)


async def test_first_reconcile_is_a_full_scan_and_sets_state(linked: PlaneWorld) -> None:
    pw = linked
    for i in range(5):
        pw.plane.add_issue(pw.plane_project_a, f"issue-{i}", NOW - timedelta(minutes=i))
    res = await _reconcile(pw)
    assert res.error is None and res.upserted == 5 and res.full_scan and res.projects == 1
    assert await _ids(pw) == {f"issue-{i}" for i in range(5)}
    async with pw.sessionmaker() as db:
        row = (await db.scalars(select(IssueCache).where(IssueCache.name == "issue-0"))).one()
        assert row.state_name == "Todo" and row.state_group == "unstarted"
    link_row = await _link_row(pw)
    assert link_row.last_reconcile_at is not None and link_row.last_error is None
    # 3 pages of 2 for work-items
    assert pw.plane.work_item_requests() == 3
    async with pw.sessionmaker() as db:
        health = await sync_health(db, uuid.UUID(pw.world.space_a))
    assert health.status == "ok" and health.last_reconcile_at is not None


async def test_paging_stops_at_overlap_window(linked: PlaneWorld) -> None:
    pw = linked
    pid = pw.plane_project_a
    last = NOW - timedelta(minutes=5)
    cutoff = last - OVERLAP  # now-15min
    pw.plane.add_issue(pid, "fresh-1", NOW - timedelta(minutes=1))
    pw.plane.add_issue(pid, "fresh-2", NOW - timedelta(minutes=2))
    pw.plane.add_issue(pid, "inside-overlap", last - timedelta(minutes=5))  # newer than cutoff
    pw.plane.add_issue(pid, "old-1", cutoff - timedelta(minutes=1))
    pw.plane.add_issue(pid, "old-2", cutoff - timedelta(minutes=30))
    pw.plane.add_issue(pid, "old-3", cutoff - timedelta(minutes=60))
    await _set_last_reconcile(pw, last)
    pw.plane.requests.clear()
    res = await _reconcile(pw)
    assert res.error is None and not res.full_scan
    # pages (size 2, newest first): [fresh-1, fresh-2], [inside-overlap, old-1 -> STOP]
    assert pw.plane.work_item_requests() == 2
    assert await _ids(pw) == {"fresh-1", "fresh-2", "inside-overlap"}
    assert res.deleted == 0


async def test_unordered_server_falls_back_to_full_scan(linked: PlaneWorld) -> None:
    pw = linked
    pid = pw.plane_project_a
    pw.plane.honour_order_by = False  # Plane ignores order_by and sorts by created_at
    # created_at order != updated_at order: an old-created item was updated recently
    # served in created_at order P, Q, R; updated_at goes 10m, 1m, 3h: P -> Q is increasing
    pw.plane.add_issue(pid, "P", NOW - timedelta(minutes=10), created=NOW - timedelta(days=1))
    pw.plane.add_issue(pid, "Q", NOW - timedelta(minutes=1), created=NOW - timedelta(days=2))
    pw.plane.add_issue(pid, "R", NOW - timedelta(hours=3), created=NOW - timedelta(days=3))
    await _set_last_reconcile(pw, NOW - timedelta(minutes=5))  # cutoff = now-15m
    res = await _reconcile(pw)
    assert res.error is None and res.full_scan
    # R is older than the cutoff: it is only cached because the order violation was detected
    assert await _ids(pw) == {"P", "Q", "R"}


async def test_full_scan_removes_issues_deleted_in_plane(linked: PlaneWorld) -> None:
    pw = linked
    pid = pw.plane_project_a
    pw.plane.add_issue(pid, "keep", NOW)
    gone = pw.plane.add_issue(pid, "gone", NOW - timedelta(minutes=1))
    pw.plane.add_issue(pid, "old", NOW - timedelta(hours=5))
    await _reconcile(pw)
    assert await _ids(pw) == {"keep", "gone", "old"}
    pw.plane.projects[pid].remove(gone)
    # an incremental run stops at the overlap window and does not look for deletions...
    res = await _reconcile(pw)
    assert not res.full_scan and await _ids(pw) == {"keep", "gone", "old"}
    # ...a full scan (also an incremental run that reaches the end) does
    res = await _reconcile(pw, full=True)
    assert res.deleted == 1 and await _ids(pw) == {"keep", "old"}


async def test_reconcile_handles_429_with_retry(linked: PlaneWorld) -> None:
    pw = linked
    pw.plane.add_issue(pw.plane_project_a, "one", NOW)
    pw.plane.rate_limit_next = 2
    res = await _reconcile(pw)
    assert res.error is None and res.upserted == 1
    assert pw.plane.work_item_requests() == 3  # two 429s, then success


async def test_reconcile_persistent_429_is_recorded_not_raised(linked: PlaneWorld) -> None:
    pw = linked
    pw.plane.add_issue(pw.plane_project_a, "one", NOW)
    pw.plane.rate_limit_always = True
    res = await _reconcile(pw)
    assert res.error is not None and "PlaneRateLimitError" in res.error
    row = await _link_row(pw)
    assert row.last_error is not None and row.last_reconcile_at is None
    for s in SENTINELS:
        assert s not in (row.last_error or "")
    async with pw.sessionmaker() as db:
        assert (await sync_health(db, uuid.UUID(pw.world.space_a))).status == "lagging"
    pw.plane.rate_limit_always = False
    assert (await _reconcile(pw)).error is None
    assert (await _link_row(pw)).last_error is None


async def test_reconcile_maps_accepted_invitation_by_email(linked: PlaneWorld) -> None:
    pw = linked
    a2 = uuid.UUID(pw.world.user_ids["09121000002"])
    async with pw.sessionmaker() as db:
        db.add(
            UserPlaneMap(
                space_id=uuid.UUID(pw.world.space_a),
                user_id=a2,
                plane_member_email="Person@X.test",
                plane_invitation_id=str(uuid.uuid4()),
            )
        )
        await db.commit()
    res = await _reconcile(pw)
    assert res.mapped == 0  # not accepted yet
    pw.plane.members = [{"id": str(uuid.uuid4()), "email": "person@x.test", "display_name": "p"}]
    res = await _reconcile(pw)
    assert res.mapped == 1
    async with pw.sessionmaker() as db:
        row = await db.get(UserPlaneMap, (uuid.UUID(pw.world.space_a), a2))
        assert row is not None and row.plane_member_id == pw.plane.members[0]["id"]


async def test_reconcile_unlinked_space_raises(pw: PlaneWorld) -> None:
    with pytest.raises(PlaneNotLinked):
        await reconcile_space(pw.sessionmaker, pw.env, uuid.UUID(pw.world.space_a))


async def test_reconcile_scoped_to_space_projects_only(linked: PlaneWorld) -> None:
    pw = linked
    stranger = str(uuid.uuid4())
    pw.plane.add_project(stranger)
    pw.plane.add_issue(stranger, "not-ours", NOW)
    pw.plane.add_issue(pw.plane_project_a, "ours", NOW)
    await _reconcile(pw)
    assert await _ids(pw) == {"ours"}


async def test_get_client_for_space_decrypts_and_calls_plane(linked: PlaneWorld) -> None:
    pw = linked
    async with pw.sessionmaker() as db:
        client = await get_client_for_space(db, uuid.UUID(pw.world.space_a), pw.env)
        assert pw.plane.api_key not in repr(client)
        try:
            members = await client.list_workspace_members()
        finally:
            await client.aclose()
        assert members == []
        with pytest.raises(PlaneNotLinked):
            await get_client_for_space(db, uuid.uuid4(), pw.env)
    assert any(r[1].startswith(f"/api/v1/workspaces/{SLUG}/members") for r in pw.plane.requests)


async def test_ensure_member_label_creates_once(linked: PlaneWorld) -> None:
    pw = linked
    pid = uuid.UUID(pw.plane_project_a)
    async with pw.sessionmaker() as db:
        user = await db.get(User, uuid.UUID(pw.world.user_ids["09121000002"]))
        assert user is not None
        client = await get_client_for_space(db, uuid.UUID(pw.world.space_a), pw.env)
        try:
            first = await ensure_member_label(client, pid, user)
            second = await ensure_member_label(client, pid, user)
        finally:
            await client.aclose()
    assert first == second
    assert [lab["name"] for lab in pw.plane.labels[pw.plane_project_a]] == [
        f"\U0001f464 {user.name}"
    ]


async def test_refresh_issue_updates_and_removes(linked: PlaneWorld) -> None:
    pw = linked
    pid = pw.plane_project_a
    item = pw.plane.add_issue(pid, "before", NOW - timedelta(minutes=3))
    space = uuid.UUID(pw.world.space_a)
    async with pw.sessionmaker() as db:
        client = await get_client_for_space(db, space, pw.env)
        try:
            row = await refresh_issue(db, client, space, uuid.UUID(pid), uuid.UUID(item["id"]))
            await db.commit()
            assert row is not None and row.name == "before" and row.state_group == "unstarted"
            item["name"] = "after"
            item["updated_at"] = (NOW).isoformat().replace("+00:00", "Z")
            row = await refresh_issue(db, client, space, uuid.UUID(pid), uuid.UUID(item["id"]))
            await db.commit()
            assert row is not None and row.name == "after"
            # unmapped Plane project -> nothing cached
            assert await refresh_issue(db, client, space, uuid.uuid4(), uuid.uuid4()) is None
            pw.plane.projects[pid].remove(item)
            assert (
                await refresh_issue(db, client, space, uuid.UUID(pid), uuid.UUID(item["id"]))
                is None
            )
            await db.commit()
        finally:
            await client.aclose()
    assert await _ids(pw) == set()


async def test_sync_health_levels(linked: PlaneWorld) -> None:
    pw = linked
    space = uuid.UUID(pw.world.space_a)
    async with pw.sessionmaker() as db:
        assert (await sync_health(db, space)).status == "ok"
        later = datetime.now(UTC)
        assert (await sync_health(db, space, at=later + timedelta(minutes=30))).status == "lagging"
        assert (await sync_health(db, space, at=later + timedelta(hours=3))).status == "down"
        assert (await sync_health(db, uuid.uuid4())).status == "down"  # not linked


async def test_pending_events_counted(linked: PlaneWorld) -> None:
    pw = linked
    await pw.post_webhook(pw.world.space_a, issue_payload(pw.plane_project_a))
    async with pw.sessionmaker() as db:
        from app.models import PlaneEvent

        await db.execute(update(PlaneEvent).values(processed_at=None))
        await db.commit()
        assert (await sync_health(db, uuid.UUID(pw.world.space_a))).pending_events == 1


@pytest.fixture
def loop_calls(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    started: list[float] = []

    async def fake_loop(sm: object, env: object, interval: float) -> None:
        started.append(interval)
        await asyncio.sleep(3600)

    monkeypatch.setattr("app.main.reconcile_loop", fake_loop)
    return started


async def test_reconcile_loop_not_started_by_default(
    make_plane_world,  # type: ignore[no-untyped-def]
    loop_calls: list[float],
) -> None:
    async with make_plane_world():
        await asyncio.sleep(0.05)
    assert loop_calls == []  # TEAMHUB_PLANE_RECONCILE_INTERVAL_SECONDS defaults to 0


async def test_reconcile_loop_started_when_interval_positive(
    make_plane_world,  # type: ignore[no-untyped-def]
    loop_calls: list[float],
) -> None:
    async with make_plane_world(plane_reconcile_interval_seconds=300):
        await asyncio.sleep(0.05)
    assert loop_calls == [300]  # started once, cancelled cleanly on shutdown


async def test_logs_never_contain_secrets(
    linked: PlaneWorld, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    caplog.set_level(logging.DEBUG)
    pw = linked
    pw.plane.add_issue(pw.plane_project_a, "x", NOW)
    pw.plane.fail_status = 500
    await _reconcile(pw)
    pw.plane.fail_status = None
    await _reconcile(pw)
    for s in (*SENTINELS, SECRET):
        assert s not in caplog.text
