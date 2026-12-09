"""Progress numbers on a seeded cache; tenancy; viewer access."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from plane_world import PlaneWorld
from sqlalchemy import insert

from app.models import UserPlaneMap
from app.progress import service
from app.progress.service import last_complete_week, plain_summary, week_bounds, week_start

from .prog_helpers import NOW, WEEK_START, seed_cycle, seed_issue


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "utcnow", lambda: NOW)


async def _get(pw: PlaneWorld, url: str, who: dict[str, str]) -> Any:
    return await pw.world.call("GET", url, who)


async def test_project_progress_numbers(pw: PlaneWorld) -> None:
    w = pw.world
    a2 = w.user_ids["09121000002"]
    p = w.proj_a
    f1 = await seed_issue(
        pw,
        p,
        "[BE] feat: Add CSV export",
        group="completed",
        labels=("Feature",),
        completed_at=NOW - timedelta(days=2),
    )
    b1 = await seed_issue(
        pw, p, "fix: crash on save", group="completed", labels=("bug",),
        completed_at=NOW - timedelta(days=3),
    )  # fmt: skip
    # completed but not linked to a TeamHub work item: counted, never listed
    await seed_issue(
        pw, p, "Plane only bug", group="completed", labels=("Bug",),
        completed_at=NOW - timedelta(hours=1), linked=False,
    )  # fmt: skip
    # old feature: counted as done, outside the 14-day window
    await seed_issue(
        pw, p, "Old feature", group="completed", labels=("Feature",),
        completed_at=NOW - timedelta(days=20),
    )  # fmt: skip
    await seed_issue(pw, p, "Cancelled thing", group="cancelled")
    await seed_issue(  # open bug, overdue, unassigned
        pw, p, "Open bug", group="started", labels=("Bug",), due=date(2026, 11, 17)
    )
    await seed_issue(  # open task, assigned, not overdue
        pw, p, "Open task", group="unstarted", due=date(2026, 11, 19), assignee=a2
    )

    r = await _get(pw, f"/v1/projects/{p}/progress", w.a2)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["project_id"] == p
    assert (body["done"], body["total"], body["percent"]) == (4, 6, 66.7)  # cancelled excluded
    assert [i["work_item_id"] for i in body["new_features"]] == [str(f1)]
    assert body["new_features"][0]["plain_summary"] == "Add CSV export"
    assert body["new_features"][0]["title"] == "[BE] feat: Add CSV export"
    assert [i["work_item_id"] for i in body["fixed_bugs"]] == [str(b1)]  # label is case-insensitive
    assert body["fixed_bugs"][0]["plain_summary"] == "Crash on save"
    assert body["kpis"] == {
        "open_bugs": 1,
        "open_tasks": 1,
        "done_this_week": 2,  # f1 (Mon) and the Plane-only bug (1h ago); b1 is last week
        "overdue": 1,
        "unassigned": 1,
    }
    assert body["sync"]["status"] in ("ok", "lagging", "down")
    assert "generated_at" in body and "current_cycle" not in body
    assert not pw.plane.requests  # no Plane calls on the request path


async def test_lists_newest_first_and_capped_at_20(pw: PlaneWorld) -> None:
    for n in range(23):
        await seed_issue(
            pw, pw.world.proj_a, f"Feature {n}", group="completed", labels=("Feature",),
            completed_at=NOW - timedelta(hours=n + 1),
        )  # fmt: skip
    body = (await _get(pw, f"/v1/projects/{pw.world.proj_a}/progress", pw.world.a2)).json()
    titles = [i["title"] for i in body["new_features"]]
    assert len(titles) == 20
    assert titles[0] == "Feature 0" and titles[-1] == "Feature 19"
    assert body["done"] == 23


async def test_done_this_week_boundary_in_tehran(pw: PlaneWorld) -> None:
    p = pw.world.proj_a
    just_before = WEEK_START - timedelta(seconds=1)  # Sunday 23:59:59 Tehran
    await seed_issue(pw, p, "before", group="completed", completed_at=just_before)
    await seed_issue(pw, p, "at", group="completed", completed_at=WEEK_START)
    body = (await _get(pw, f"/v1/projects/{p}/progress", pw.world.a2)).json()
    assert body["kpis"]["done_this_week"] == 1
    # the pure helpers agree: Monday 00:00 Asia/Tehran == Sunday 20:30 UTC
    assert week_start(NOW) == WEEK_START
    assert week_start(WEEK_START) == WEEK_START
    assert week_start(just_before) == WEEK_START - timedelta(days=7)
    assert week_bounds(date(2026, 11, 16)) == (WEEK_START, WEEK_START + timedelta(days=7))
    assert last_complete_week(NOW) == date(2026, 11, 9)


async def test_overdue_excludes_closed_and_today(pw: PlaneWorld) -> None:
    p = pw.world.proj_a
    today = NOW.astimezone(service.TEHRAN).date()
    await seed_issue(pw, p, "late", group="started", due=today - timedelta(days=1))
    await seed_issue(pw, p, "today", group="started", due=today)
    await seed_issue(pw, p, "late but done", group="completed", due=today - timedelta(days=5))
    await seed_issue(pw, p, "late but cancelled", group="cancelled", due=today - timedelta(days=5))
    body = (await _get(pw, f"/v1/projects/{p}/progress", pw.world.a2)).json()
    assert body["kpis"]["overdue"] == 1


async def test_unassigned_uses_effective_assignee(pw: PlaneWorld) -> None:
    w = pw.world
    p = w.proj_a
    mapped_user = w.user_ids["09121000002"]
    async with pw.sessionmaker() as db:
        await db.execute(
            insert(UserPlaneMap).values(
                space_id=uuid.UUID(w.space_a),
                user_id=uuid.UUID(mapped_user),
                plane_member_id="plane-member-2",
            )
        )
        await db.commit()
    await seed_issue(pw, p, "teamhub owner", assignee=w.user_ids["09121000001"])
    await seed_issue(pw, p, "plane owner (mapped)", plane_assignees=("plane-member-2",))
    await seed_issue(pw, p, "plane owner (unknown)", plane_assignees=("someone-else",))
    await seed_issue(pw, p, "nobody", linked=False)
    body = (await _get(pw, f"/v1/projects/{p}/progress", w.a2)).json()
    assert body["kpis"]["unassigned"] == 2  # unknown Plane member + nobody


async def test_current_cycle(pw: PlaneWorld) -> None:
    p = pw.world.proj_a
    today = NOW.astimezone(service.TEHRAN).date()
    await seed_cycle(
        pw, p, "cyc-old", "Old", today - timedelta(days=30), today - timedelta(days=16)
    )
    await seed_cycle(
        pw, p, "cyc-now", "Sprint 7", today - timedelta(days=3), today + timedelta(days=4)
    )
    await seed_issue(pw, p, "a", group="completed", cycle_id="cyc-now", completed_at=NOW)
    await seed_issue(pw, p, "b", group="started", cycle_id="cyc-now")
    await seed_issue(pw, p, "c", group="cancelled", cycle_id="cyc-now")
    await seed_issue(pw, p, "d", group="started", cycle_id="cyc-old")
    cycle = (await _get(pw, f"/v1/projects/{p}/progress", pw.world.a2)).json()["current_cycle"]
    assert cycle == {
        "name": "Sprint 7",
        "start_date": str(today - timedelta(days=3)),
        "end_date": str(today + timedelta(days=4)),
        "done": 1,
        "total": 2,
        "percent": 50.0,
    }


async def test_space_progress_hides_hidden_projects_and_sums_kpis(pw: PlaneWorld) -> None:
    w = pw.world
    await seed_issue(pw, w.proj_a, "open a", group="started", labels=("Bug",))
    await seed_issue(pw, w.proj_a_hidden, "secret bug", group="started", labels=("Bug",))

    member = (await _get(pw, f"/v1/spaces/{w.space_a}/progress", w.a2)).json()
    assert [p["project_id"] for p in member["projects"]] == [w.proj_a]
    assert member["kpis"]["open_bugs"] == 1
    assert member["space_id"] == w.space_a and "generated_at" in member

    insider = (await _get(pw, f"/v1/spaces/{w.space_a}/progress", w.a1)).json()
    assert {p["project_id"] for p in insider["projects"]} == {w.proj_a, w.proj_a_hidden}
    assert insider["kpis"]["open_bugs"] == 2

    r = await _get(pw, f"/v1/projects/{w.proj_a_hidden}/progress", w.a2)
    assert r.status_code == 404
    assert (await _get(pw, f"/v1/projects/{w.proj_a_hidden}/progress", w.a1)).status_code == 200


async def test_viewer_can_read_progress(pw: PlaneWorld) -> None:
    w = pw.world
    assert (await _get(pw, f"/v1/projects/{w.proj_a}/progress", w.a3)).status_code == 200
    assert (await _get(pw, f"/v1/spaces/{w.space_a}/progress", w.a3)).status_code == 200


async def test_cross_space_is_404_on_all_four_operations(pw: PlaneWorld) -> None:
    w = pw.world
    urls = [
        f"/v1/projects/{w.proj_a}/progress",
        f"/v1/spaces/{w.space_a}/progress",
        f"/v1/spaces/{w.space_a}/events",
        f"/v1/spaces/{w.space_a}/digest",
    ]
    for url in urls:
        r = await _get(pw, url, w.b1)
        assert r.status_code == 404, url
        assert r.json()["code"] == "not_found"
        # identical to a space that does not exist
        ghost = url.replace(w.space_a, str(uuid.uuid4())).replace(w.proj_a, str(uuid.uuid4()))
        assert (await _get(pw, ghost, w.b1)).json()["code"] == "not_found"
    for url in (
        f"/v1/projects/{w.proj_b}/progress",
        f"/v1/spaces/{w.space_b}/progress",
        f"/v1/spaces/{w.space_b}/events",
        f"/v1/spaces/{w.space_b}/digest",
    ):
        assert (await _get(pw, url, w.a1)).status_code == 404, url
        assert (await _get(pw, url, {})).status_code == 401, url


def test_plain_summary() -> None:
    assert plain_summary("[BE] fix: handle empty list") == "Handle empty list"
    assert plain_summary("feat(api)!: Add export") == "Add export"
    assert plain_summary("[Mobile+BE] [urgent] Login") == "Login"
    assert plain_summary("Refactor: ") == "Refactor:"
    assert plain_summary("plain title") == "Plain title"


def test_week_start_datetime_is_aware() -> None:
    assert week_start(datetime(2026, 11, 22, 23, 0, tzinfo=UTC)).tzinfo is not None
