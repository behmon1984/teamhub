"""Plane -> TeamHub work item mirroring (T12b)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from plane_helpers import deleted_payload, issue_payload
from plane_world import SECRET_B, PlaneWorld
from sqlalchemy import func, select

from app.cli import main
from app.config import get_settings
from app.models import (
    IssueCache,
    Notification,
    Project,
    Space,
    SyncState,
    UserPlaneMap,
    WorkItem,
    WorkItemKind,
    WorkPriority,
)
from app.plane_sync.mirror import ensure_mirrored_work_item, html_to_text
from app.plane_sync.reconcile import reconcile_space

A1, A2 = "09121000001", "09121000002"
MEMBER_ID = "33333333-3333-3333-3333-333333333333"
STARTED = {"id": "s1", "name": "In progress", "group": "started"}
DONE = {"id": "s2", "name": "Done", "group": "completed"}


def _label(name: str) -> dict[str, str]:
    return {"id": str(uuid.uuid4()), "name": name}


async def _items(pw: PlaneWorld, space: str | None = None) -> list[WorkItem]:
    async with pw.sessionmaker() as db:
        return list(
            await db.scalars(
                select(WorkItem)
                .where(WorkItem.space_id == uuid.UUID(space or pw.world.space_a))
                .order_by(WorkItem.created_at, WorkItem.id)
            )
        )


async def _map_member(pw: PlaneWorld, phone: str, member_id: str = MEMBER_ID) -> None:
    async with pw.sessionmaker() as db:
        db.add(
            UserPlaneMap(
                space_id=uuid.UUID(pw.world.space_a),
                user_id=uuid.UUID(pw.world.user_ids[phone]),
                plane_member_id=member_id,
            )
        )
        await db.commit()


async def _post(pw: PlaneWorld, payload: dict[str, Any], space: str | None = None) -> None:
    r = await pw.post_webhook(space or pw.world.space_a, payload)
    assert r.status_code == 200, r.text


async def test_webhook_issue_gets_mirrored_item(pw: PlaneWorld) -> None:
    await _map_member(pw, A2)
    payload = issue_payload(
        pw.plane_project_a,
        action="create",
        name="Login crashes",
        state=STARTED,
        labels=[_label("Bug")],
        assignees=[{"id": MEMBER_ID}],
    )
    payload["data"]["description_html"] = "<p>Steps:<br>tap <b>login</b></p><script>x()</script>"
    await _post(pw, payload)
    (item,) = await _items(pw)
    assert item.origin == "plane" and item.created_by is None
    assert item.kind is WorkItemKind.bug and item.title == "Login crashes"
    assert item.priority is WorkPriority.high
    assert str(item.assignee_id) == pw.world.user_ids[A2]
    assert item.sync_state is SyncState.synced
    assert item.plane_issue_id == payload["data"]["id"]
    assert item.description == "Steps:\ntap login"

    r = await pw.world.call("GET", f"/v1/work-items/{item.id}", pw.world.a2)
    assert r.status_code == 200, r.text
    body = r.json()
    assert "created_by" not in body
    assert body["kind"] == "bug" and body["assignee"]["id"] == pw.world.user_ids[A2]


async def test_feature_label_task_kind_and_unknown_priority(pw: PlaneWorld) -> None:
    payload = issue_payload(pw.plane_project_a, labels=[_label("Feature")], state=STARTED)
    payload["data"]["priority"] = "none"
    await _post(pw, payload)
    (item,) = await _items(pw)
    assert item.kind is WorkItemKind.task and item.priority is WorkPriority.medium
    assert item.assignee_id is None


async def test_member_label_rule_assigns(pw: PlaneWorld) -> None:
    payload = issue_payload(
        pw.plane_project_a, labels=[_label("\U0001f464 a2")], assignees=[], state=STARTED
    )
    await _post(pw, payload)
    (item,) = await _items(pw)
    assert str(item.assignee_id) == pw.world.user_ids[A2]


async def test_webhook_idempotent_and_updates_refresh_title(pw: PlaneWorld) -> None:
    issue_id = str(uuid.uuid4())
    payload = issue_payload(pw.plane_project_a, issue_id=issue_id, name="One", state=STARTED)
    await _post(pw, payload)
    await _post(pw, payload)  # identical body: stored once, nothing duplicated
    later = datetime.now(UTC) + timedelta(minutes=1)
    upd = issue_payload(
        pw.plane_project_a,
        issue_id=issue_id,
        name="One renamed",
        state=STARTED,
        labels=[_label("Bug")],
        updated=later,
    )
    await _post(pw, upd)
    (item,) = await _items(pw)
    assert item.title == "One renamed" and item.kind is WorkItemKind.bug


async def test_concurrent_mirror_creates_one_row(pw: PlaneWorld) -> None:
    issue_id = str(uuid.uuid4())
    space = uuid.UUID(pw.world.space_a)
    async with pw.sessionmaker() as db:
        db.add(
            IssueCache(
                space_id=space,
                plane_issue_id=issue_id,
                project_id=uuid.UUID(pw.world.proj_a),
                name="Racy",
                label_names=["Bug"],
                state_group="started",
            )
        )
        await db.commit()

    async def attempt() -> bool:
        async with pw.sessionmaker() as db:
            project = await db.get(Project, uuid.UUID(pw.world.proj_a))
            row = await db.get(IssueCache, (space, issue_id))
            assert project is not None and row is not None
            created = await ensure_mirrored_work_item(db, space, project, row)
            await db.commit()
            return created

    results = await asyncio.gather(attempt(), attempt(), attempt())
    assert sorted(results) == [False, False, True]
    assert len(await _items(pw)) == 1


async def test_reconcile_mirrors_and_full_scan_cancels_deleted(pw: PlaneWorld) -> None:
    pid = pw.plane_project_a
    await _map_member(pw, A1)
    bug = pw.plane.add_issue(pid, "Reconciled bug", datetime.now(UTC))
    gone = pw.plane.add_issue(pid, "Soon deleted", datetime.now(UTC) - timedelta(seconds=5))
    label = _label("Bug")
    pw.plane.labels[pid].append(label)
    bug["labels"] = [label["id"]]
    bug["assignees"] = [MEMBER_ID]
    space = uuid.UUID(pw.world.space_a)
    res = await reconcile_space(pw.sessionmaker, pw.env, space)
    assert res.error is None and res.mirrored == 2
    items = {i.title: i for i in await _items(pw)}
    assert items["Reconciled bug"].kind is WorkItemKind.bug
    assert str(items["Reconciled bug"].assignee_id) == pw.world.user_ids[A1]
    assert items["Soon deleted"].kind is WorkItemKind.task

    await reconcile_space(pw.sessionmaker, pw.env, space)  # second run: no duplicates
    assert len(await _items(pw)) == 2

    pw.plane.projects[pid].remove(gone)
    res = await reconcile_space(pw.sessionmaker, pw.env, space, full=True)
    assert res.deleted == 1
    items = {i.title: i for i in await _items(pw)}
    assert items["Soon deleted"].local_state_group == "cancelled"
    assert items["Soon deleted"].sync_state is SyncState.local_only
    assert items["Reconciled bug"].local_state_group == "backlog"


async def test_teamhub_created_item_not_duplicated_or_overwritten(pw: PlaneWorld) -> None:
    issue_id = str(uuid.uuid4())
    async with pw.sessionmaker() as db:
        db.add(
            WorkItem(
                space_id=uuid.UUID(pw.world.space_a),
                project_id=uuid.UUID(pw.world.proj_a),
                kind=WorkItemKind.task,
                title="Mine",
                description="my text",
                priority=WorkPriority.low,
                assignee_id=uuid.UUID(pw.world.user_ids[A1]),
                plane_issue_id=issue_id,
                created_by=uuid.UUID(pw.world.user_ids[A1]),
                sync_state=SyncState.synced,
            )
        )
        await db.commit()
    payload = issue_payload(
        pw.plane_project_a,
        issue_id=issue_id,
        name="Renamed in Plane",
        labels=[_label("Bug")],
        state=STARTED,
    )
    await _post(pw, payload)
    (item,) = await _items(pw)
    assert (item.title, item.kind, item.description) == ("Mine", WorkItemKind.task, "my text")
    assert item.priority is WorkPriority.low and item.origin == "teamhub"
    assert str(item.assignee_id) == pw.world.user_ids[A1]
    async with pw.sessionmaker() as db:
        row = await db.get(IssueCache, (uuid.UUID(pw.world.space_a), issue_id))
        assert row is not None and row.name == "Renamed in Plane"

    # an issue TeamHub itself creates in Plane is never mirrored by the webhook (race with create)
    own = issue_payload(pw.plane_project_a, state=STARTED)
    own["data"]["external_source"] = "teamhub"
    await _post(pw, own)
    assert len(await _items(pw)) == 1


async def test_delete_cancels_plane_origin_only(pw: PlaneWorld) -> None:
    mine = str(uuid.uuid4())
    async with pw.sessionmaker() as db:
        db.add(
            WorkItem(
                space_id=uuid.UUID(pw.world.space_a),
                project_id=uuid.UUID(pw.world.proj_a),
                kind=WorkItemKind.task,
                title="Mine",
                priority=WorkPriority.medium,
                plane_issue_id=mine,
                created_by=uuid.UUID(pw.world.user_ids[A1]),
                sync_state=SyncState.synced,
            )
        )
        await db.commit()
    theirs = str(uuid.uuid4())
    await _post(pw, issue_payload(pw.plane_project_a, issue_id=theirs, state=STARTED))
    await _post(pw, deleted_payload(theirs))
    await _post(pw, deleted_payload(mine))
    items = {i.plane_issue_id: i for i in await _items(pw)}
    assert items[theirs].local_state_group == "cancelled"
    assert items[theirs].sync_state is SyncState.local_only
    assert items[mine].local_state_group == "backlog"
    assert items[mine].sync_state is SyncState.synced

    # the issue reappears: the mirrored item is revived
    await _post(
        pw,
        issue_payload(
            pw.plane_project_a,
            issue_id=theirs,
            state=STARTED,
            updated=datetime.now(UTC) + timedelta(minutes=2),
        ),
    )
    revived = {i.plane_issue_id: i for i in await _items(pw)}[theirs]
    assert revived.sync_state is SyncState.synced and revived.local_state_group == "backlog"


async def test_cross_space_isolation(pw: PlaneWorld) -> None:
    payload = issue_payload(pw.plane_project_a, state=STARTED)
    await _post(pw, payload)
    (item,) = await _items(pw)
    w = pw.world
    assert (await w.call("GET", f"/v1/work-items/{item.id}", w.b1)).status_code == 404
    assert (await w.call("GET", f"/v1/work-items/{item.id}", w.a2)).status_code == 200
    # the same Plane project id delivered to space B (not mapped there) mirrors nothing
    r = await pw.post_webhook(w.space_b, issue_payload(pw.plane_project_a, state=STARTED), SECRET_B)
    assert r.status_code == 200, r.text
    assert await _items(pw, w.space_b) == []
    async with pw.sessionmaker() as db:
        assert await db.scalar(select(func.count()).select_from(WorkItem)) == 1


async def test_mirroring_sends_no_notifications(pw: PlaneWorld) -> None:
    await _map_member(pw, A2)
    await _post(
        pw,
        issue_payload(
            pw.plane_project_a,
            action="create",
            labels=[_label("Bug")],
            assignees=[{"id": MEMBER_ID}],
            state=STARTED,
        ),
    )
    assert len(await _items(pw)) == 1
    async with pw.sessionmaker() as db:
        assert await db.scalar(select(func.count()).select_from(Notification)) == 0


async def test_backfill_dry_run_then_apply(
    pw: PlaneWorld, db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    space = uuid.UUID(pw.world.space_a)
    async with pw.sessionmaker() as db:
        slug = (await db.get(Space, space)).slug  # type: ignore[union-attr]
        for name, labels in (("Old bug", ["Bug"]), ("Old thing", [])):
            db.add(
                IssueCache(
                    space_id=space,
                    plane_issue_id=str(uuid.uuid4()),
                    project_id=uuid.UUID(pw.world.proj_a),
                    name=name,
                    label_names=labels,
                    state_group="started",
                )
            )
        await db.commit()
    monkeypatch.setenv("TEAMHUB_DATABASE_URL", db_url)
    get_settings.cache_clear()

    rc = await asyncio.to_thread(main, ["plane-mirror-backfill", "--space", slug])
    out = capsys.readouterr().out
    assert rc == 0 and f"{slug}: would mirror 2 issue(s)" in out
    assert await _items(pw) == []

    rc = await asyncio.to_thread(main, ["plane-mirror-backfill", "--space", slug, "--apply"])
    assert rc == 0 and f"{slug}: mirrored 2 issue(s)" in capsys.readouterr().out
    assert sorted(i.title for i in await _items(pw)) == ["Old bug", "Old thing"]

    rc = await asyncio.to_thread(main, ["plane-mirror-backfill", "--space", slug, "--apply"])
    assert f"{slug}: mirrored 0 issue(s)" in capsys.readouterr().out and rc == 0
    get_settings.cache_clear()


async def test_progress_and_digest_include_plane_only_issues(pw: PlaneWorld) -> None:
    w = pw.world
    await _post(
        pw,
        issue_payload(
            pw.plane_project_a,
            name="[BE] feat: Plane-only feature",
            state=DONE,
            labels=[_label("Feature")],
        ),
    )
    await _post(
        pw,
        issue_payload(
            pw.plane_project_a, name="fix: Plane-only bug", state=DONE, labels=[_label("Bug")]
        ),
    )
    ids = {i.title: str(i.id) for i in await _items(pw)}
    assert len(ids) == 2
    r = await w.call("GET", f"/v1/projects/{w.proj_a}/progress", w.a2)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [i["work_item_id"] for i in body["new_features"]] == [
        ids["[BE] feat: Plane-only feature"]
    ]
    assert [i["work_item_id"] for i in body["fixed_bugs"]] == [ids["fix: Plane-only bug"]]
    assert body["new_features"][0]["plain_summary"] == "Plane-only feature"

    this_monday = (datetime.now(UTC) - timedelta(days=datetime.now(UTC).weekday())).date()
    r = await w.call(
        "GET",
        f"/v1/spaces/{w.space_a}/digest",
        w.a2,
        params={"week_of": this_monday.isoformat()},
    )
    assert r.status_code == 200, r.text
    entry = next(e for e in r.json()["projects"] if e["project"]["id"] == w.proj_a)
    assert {i["id"] for i in entry["opened"]} == set(ids.values())
    assert {i["work_item_id"] for i in entry["completed"]} == set(ids.values())


def test_html_to_text_is_safe() -> None:
    assert html_to_text("<p>a &amp; b</p><style>x{}</style><ul><li>one</li><li>two</li></ul>") == (
        "a & b\none\ntwo"
    )
    assert html_to_text(None) == "" and html_to_text("<<<") != "<script>"
