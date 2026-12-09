"""Private notes / to-dos: CRUD, privacy, voice rules, week filter, note -> work item."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from tenancy_helpers import A1, A2, A3
from wi_helpers import WiWorld

from app.notes.service import week_bounds

NOT_FOUND = "/v1/notes/" + str(uuid.uuid4())


async def _note(ww: WiWorld, who: dict[str, str], **body: Any) -> dict[str, Any]:
    r = await ww.call("POST", "/v1/notes", who, json=body)
    assert r.status_code == 201, r.text
    out: dict[str, Any] = r.json()
    return out


async def _todo(ww: WiWorld, who: dict[str, str], **body: Any) -> dict[str, Any]:
    body.setdefault("text", "buy milk")
    r = await ww.call("POST", "/v1/todos", who, json=body)
    assert r.status_code == 201, r.text
    out: dict[str, Any] = r.json()
    return out


# ---- notes CRUD ------------------------------------------------------------------------


async def test_note_crud_and_soft_delete(ww: WiWorld) -> None:
    n = await _note(ww, ww.w.a2, title="T", body="hello")
    assert n["title"] == "T" and n["body"] == "hello" and n["voice"] is None
    assert (await ww.call("GET", f"/v1/notes/{n['id']}", ww.w.a2)).json()["id"] == n["id"]
    r = await ww.call("PATCH", f"/v1/notes/{n['id']}", ww.w.a2, json={"body": "bye"})
    assert r.status_code == 200 and r.json()["body"] == "bye" and r.json()["title"] == "T"
    await _note(ww, ww.w.a2, body="second")
    page = (await ww.call("GET", "/v1/notes?limit=1", ww.w.a2)).json()
    assert len(page["items"]) == 1 and page["next_cursor"]
    page2 = (
        await ww.call("GET", f"/v1/notes?limit=1&cursor={page['next_cursor']}", ww.w.a2)
    ).json()
    assert page2["items"][0]["id"] != page["items"][0]["id"] and page2["next_cursor"] is None
    assert (await ww.call("DELETE", f"/v1/notes/{n['id']}", ww.w.a2)).status_code == 204
    assert (await ww.call("GET", f"/v1/notes/{n['id']}", ww.w.a2)).status_code == 404
    assert (await ww.call("DELETE", f"/v1/notes/{n['id']}", ww.w.a2)).status_code == 404
    rows = await ww.sql("SELECT deleted_at FROM notes WHERE id = :i", i=n["id"])
    assert rows[0][0] is not None  # soft delete
    ids = [i["id"] for i in (await ww.call("GET", "/v1/notes", ww.w.a2)).json()["items"]]
    assert n["id"] not in ids


async def test_note_validation(ww: WiWorld) -> None:
    r = await ww.call("POST", "/v1/notes", ww.w.a2, json={"body": "x" * 50001})
    assert r.status_code in (400, 422)
    r = await ww.call("POST", "/v1/notes", ww.w.a2, json={"bogus": 1})
    assert r.status_code in (400, 422)
    assert (await _note(ww, ww.w.a2, body="x" * 50000))["body"] == "x" * 50000
    assert (await ww.call("GET", "/v1/notes", None)).status_code == 401


# ---- privacy ---------------------------------------------------------------------------


async def test_other_users_and_superadmin_get_identical_404(ww: WiWorld) -> None:
    n = await _note(ww, ww.w.a2, title="secret", body="mine")
    t = await _todo(ww, ww.w.a2)
    unknown_note = await ww.call("GET", NOT_FOUND, ww.w.a2)
    unknown_todo = await ww.call("PATCH", f"/v1/todos/{uuid.uuid4()}", ww.w.a2, json={"done": True})
    for who in (ww.w.a1, ww.w.a3, ww.w.b1, ww.w.admin):
        for method, url, kw in (
            ("GET", f"/v1/notes/{n['id']}", {}),
            ("PATCH", f"/v1/notes/{n['id']}", {"json": {"body": "x"}}),
            ("DELETE", f"/v1/notes/{n['id']}", {}),
            (
                "POST",
                f"/v1/notes/{n['id']}/to-work-item",
                {"json": {"project_id": ww.w.proj_a, "kind": "task"}},
            ),
        ):
            r = await ww.call(method, url, who, **kw)
            assert r.status_code == 404, (method, url, r.text)
            if method == "GET":
                assert r.json()["detail"] == unknown_note.json()["detail"]
        for method, url, kw in (
            ("PATCH", f"/v1/todos/{t['id']}", {"json": {"done": True}}),
            ("DELETE", f"/v1/todos/{t['id']}", {}),
        ):
            r = await ww.call(method, url, who, **kw)
            assert r.status_code == 404, (method, url, r.text)
        r = await ww.call("PATCH", f"/v1/todos/{t['id']}", who, json={"done": True})
        assert r.json()["detail"] == unknown_todo.json()["detail"]
        assert (await ww.call("GET", "/v1/notes", who)).json()["items"] == []
        assert (await ww.call("GET", "/v1/todos", who)).json()["items"] == []
    # untouched for the owner
    assert (await ww.call("GET", f"/v1/notes/{n['id']}", ww.w.a2)).json()["body"] == "mine"
    todos = (await ww.call("GET", "/v1/todos", ww.w.a2)).json()["items"]
    assert [x["done"] for x in todos] == [False]


# ---- voice -----------------------------------------------------------------------------


async def test_voice_ownership_and_linking(ww: WiWorld) -> None:
    v = await ww.voice(ww.w.a2)
    n = await _note(ww, ww.w.a2, body="spoken", voice_id=v["id"])
    assert n["voice"]["id"] == v["id"] and n["voice"]["audio_url"]
    got = (await ww.call("GET", f"/v1/notes/{n['id']}", ww.w.a2)).json()
    assert got["voice"]["id"] == v["id"]
    # already linked: other note, a todo and a message are all refused
    r = await ww.call("POST", "/v1/notes", ww.w.a2, json={"voice_id": v["id"]})
    assert r.status_code == 422
    r = await ww.call("POST", "/v1/todos", ww.w.a2, json={"text": "x", "voice_id": v["id"]})
    assert r.status_code == 422
    r = await ww.call(
        "POST", f"/v1/channels/{ww.ch_a}/messages", ww.w.a2, json={"body": "", "voice_id": v["id"]}
    )
    assert r.status_code == 422
    # someone else's voice is refused with the same generic error as an unknown id
    foreign = await ww.voice(ww.w.a1)
    r1 = await ww.call("POST", "/v1/notes", ww.w.a2, json={"voice_id": foreign["id"]})
    r2 = await ww.call("POST", "/v1/notes", ww.w.a2, json={"voice_id": str(uuid.uuid4())})
    assert r1.status_code == r2.status_code == 422 and r1.json()["detail"] == r2.json()["detail"]
    # re-sending the note's own voice on update is fine; a todo can carry its own voice
    r = await ww.call("PATCH", f"/v1/notes/{n['id']}", ww.w.a2, json={"voice_id": v["id"]})
    assert r.status_code == 200
    v2 = await ww.voice(ww.w.a2)
    t = await _todo(ww, ww.w.a2, voice_id=v2["id"])
    assert t["voice"]["id"] == v2["id"]
    todos = (await ww.call("GET", "/v1/todos", ww.w.a2)).json()["items"]
    assert todos[0]["voice"]["id"] == v2["id"]


# ---- todos -----------------------------------------------------------------------------


async def test_todo_crud_and_date_filters(ww: WiWorld) -> None:
    # 2026-11-14 is a Saturday; the week runs to Friday 2026-11-20
    assert week_bounds(date(2026, 11, 14)) == (date(2026, 11, 14), date(2026, 11, 20))
    assert week_bounds(date(2026, 11, 20)) == (date(2026, 11, 14), date(2026, 11, 20))
    assert week_bounds(date(2026, 11, 21)) == (date(2026, 11, 21), date(2026, 11, 27))
    days = ["2026-11-13", "2026-11-14", "2026-11-17", "2026-11-20", "2026-11-21"]
    for d in days:
        await _todo(ww, ww.w.a2, text=f"t {d}", date=d)
    week = (await ww.call("GET", "/v1/todos?week_of=2026-11-18", ww.w.a2)).json()["items"]
    assert [t["date"] for t in week] == days[1:4]
    one = (await ww.call("GET", "/v1/todos?date=2026-11-21", ww.w.a2)).json()["items"]
    assert [t["text"] for t in one] == ["t 2026-11-21"]
    both = await ww.call("GET", "/v1/todos?date=2026-11-21&week_of=2026-11-21", ww.w.a2)
    assert both.status_code == 400
    assert (await ww.call("GET", "/v1/todos?date=nope", ww.w.a2)).status_code in (400, 422)

    t = (await ww.call("GET", "/v1/todos?date=2026-11-17", ww.w.a2)).json()["items"][0]
    r = await ww.call("PATCH", f"/v1/todos/{t['id']}", ww.w.a2, json={"done": True, "text": "new"})
    assert r.status_code == 200 and r.json()["done"] is True and r.json()["text"] == "new"
    r = await ww.call("PATCH", f"/v1/todos/{t['id']}", ww.w.a2, json={"date": "2026-11-18"})
    assert r.json()["date"] == "2026-11-18" and r.json()["done"] is True
    assert (await ww.call("DELETE", f"/v1/todos/{t['id']}", ww.w.a2)).status_code == 204
    assert (await ww.call("DELETE", f"/v1/todos/{t['id']}", ww.w.a2)).status_code == 404
    rows = await ww.sql("SELECT count(*) FROM todos WHERE id = :i", i=t["id"])
    assert rows[0][0] == 0  # hard delete

    first = (await ww.call("GET", "/v1/todos?limit=2", ww.w.a2)).json()
    assert len(first["items"]) == 2 and first["next_cursor"]
    r = await ww.call("POST", "/v1/todos", ww.w.a2, json={"date": "2026-11-17"})
    assert r.status_code == 422  # text required
    no_date = await _todo(ww, ww.w.a2)
    assert no_date["date"] and no_date["done"] is False


# ---- note -> work item -----------------------------------------------------------------


def _to_wi(project: str, **kw: Any) -> dict[str, Any]:
    return {"project_id": project, "kind": "task", **kw}


async def test_note_to_work_item_happy_path(ww: WiWorld) -> None:
    v = await ww.voice(ww.w.a2)
    n = await _note(ww, ww.w.a2, title="Fix login", body="steps\nmore", voice_id=v["id"])
    r = await ww.call(
        "POST",
        f"/v1/notes/{n['id']}/to-work-item",
        ww.w.a2,
        json=_to_wi(ww.w.proj_a, kind="bug", priority="high", assignee_id=ww.w.user_ids[A1]),
    )
    assert r.status_code == 201, r.text
    wi = r.json()
    assert wi["title"] == "Fix login" and wi["description"] == "steps\nmore"
    assert wi["kind"] == "bug" and wi["priority"] == "high"
    assert wi["live_status"] == "synced" and wi["plane_issue_id"]
    assert wi["assignee"]["id"] == ww.w.user_ids[A1]
    assert wi["voice"]["id"] == v["id"]  # voice moved to the work item
    (create,) = [w for w in ww.plane.writes if w[0] == "POST" and w[1] == "work-items"]
    assert create[2]["name"] == "Fix login"
    rows = await ww.sql("SELECT work_item_id, voice_id FROM notes WHERE id = :i", i=n["id"])
    assert str(rows[0][0]) == wi["id"] and rows[0][1] is None
    got = (await ww.call("GET", f"/v1/notes/{n['id']}", ww.w.a2)).json()
    assert got["voice"] is None
    # second conversion -> 409, nothing more sent to Plane
    ww.plane.writes.clear()
    again = await ww.call(
        "POST", f"/v1/notes/{n['id']}/to-work-item", ww.w.a2, json=_to_wi(ww.w.proj_a)
    )
    assert again.status_code == 409 and again.json()["code"] == "conflict"
    assert not ww.plane.writes
    assert (await ww.sql("SELECT count(*) FROM work_items"))[0][0] == 1


async def test_note_title_falls_back_to_first_line_and_local_only(ww: WiWorld) -> None:
    n = await _note(ww, ww.w.a2, body="First line\nrest")
    r = await ww.call(
        "POST",
        f"/v1/notes/{n['id']}/to-work-item",
        ww.w.a2,
        json=_to_wi(ww.w.proj_a, create_in_plane=False),
    )
    assert r.status_code == 201
    assert r.json()["title"] == "First line" and r.json()["live_status"] == "local_only"
    assert not ww.plane.writes
    empty = await _note(ww, ww.w.a2)
    r = await ww.call(
        "POST", f"/v1/notes/{empty['id']}/to-work-item", ww.w.a2, json=_to_wi(ww.w.proj_a)
    )
    assert r.status_code == 422


async def test_plane_failure_leaves_note_unconverted(ww: WiWorld) -> None:
    v = await ww.voice(ww.w.a2)
    n = await _note(ww, ww.w.a2, title="T", body="b", voice_id=v["id"])
    ww.plane.fail_writes[("POST", "work-items")] = 503
    r = await ww.call(
        "POST", f"/v1/notes/{n['id']}/to-work-item", ww.w.a2, json=_to_wi(ww.w.proj_a)
    )
    assert r.status_code == 502 and r.json()["code"] == "plane_unavailable"
    assert (await ww.sql("SELECT count(*) FROM work_items"))[0][0] == 0
    rows = await ww.sql("SELECT work_item_id, voice_id FROM notes WHERE id = :i", i=n["id"])
    assert rows[0][0] is None and str(rows[0][1]) == v["id"]
    ww.plane.fail_writes.clear()
    r = await ww.call(
        "POST", f"/v1/notes/{n['id']}/to-work-item", ww.w.a2, json=_to_wi(ww.w.proj_a)
    )
    assert r.status_code == 201


async def test_note_to_work_item_access_rules(ww: WiWorld) -> None:
    n3 = await _note(ww, ww.w.a3, title="viewer note")
    r = await ww.call(
        "POST", f"/v1/notes/{n3['id']}/to-work-item", ww.w.a3, json=_to_wi(ww.w.proj_a)
    )
    assert r.status_code == 403 and r.json()["code"] == "forbidden_role"
    n2 = await _note(ww, ww.w.a2, title="n")
    # hidden project (a2 is not a project member) and a project of another space -> 404
    for proj in (ww.w.proj_a_hidden, ww.w.proj_b, str(uuid.uuid4())):
        r = await ww.call("POST", f"/v1/notes/{n2['id']}/to-work-item", ww.w.a2, json=_to_wi(proj))
        assert r.status_code == 404, (proj, r.text)
    assert (await ww.sql("SELECT count(*) FROM work_items"))[0][0] == 0
    assert (await ww.sql("SELECT work_item_id FROM notes WHERE id = :i", i=n2["id"]))[0][0] is None
    assert A2 and A3  # phones used by the world fixtures
