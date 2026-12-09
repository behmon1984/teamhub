"""Create (message / bug form), mirror, update, comments, relations, tenancy."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from tenancy_helpers import A1, A2, A3, B1
from wi_helpers import WiWorld, random_id

from app.work_items import hooks

XSS = "<script>alert('x')</script> & more"


def _no_rid(body: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k != "request_id"}


async def _convert(ww: WiWorld, who: dict[str, str], message_id: str, **body: Any) -> Any:
    return await ww.call(
        "POST",
        f"/v1/messages/{message_id}/work-item",
        who,
        json={"kind": "bug", **body},
    )


# ---- create from message --------------------------------------------------------------


async def test_convert_message_plane_first_and_badge(ww: WiWorld) -> None:
    msg = await ww.msg(ww.w.a2, body=XSS)
    assignee = ww.w.user_ids[A1]
    r = await _convert(ww, ww.w.a2, msg["id"], assignee_id=assignee, priority="high")
    assert r.status_code == 201, r.text
    wi = r.json()
    assert wi["live_status"] == "synced" and wi["plane_issue_id"]
    assert wi["kind"] == "bug" and wi["priority"] == "high"
    assert wi["state_group"] == "unstarted" and wi["assignee"]["id"] == assignee
    assert wi["source_message_id"] == msg["id"]
    assert wi["plane_url"].startswith("https://plane.test/acme/projects/")
    assert set(wi["labels"]) == {"Bug", "\U0001f464 a1"}
    # Plane got escaped HTML, never the raw tag
    (create,) = [w for w in ww.plane.writes if w[0] == "POST" and w[1] == "work-items"]
    html = create[2]["description_html"]
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert create[2]["external_source"] == "teamhub" and create[2]["external_id"] == wi["id"]
    # badge on the message list
    items = (await ww.call("GET", f"/v1/channels/{ww.ch_a}/messages", ww.w.a1)).json()["items"]
    badge = items[0]["work_item"]
    assert badge["id"] == wi["id"] and badge["state_group"] == "unstarted"
    assert items[0]["kind"] == "bug"
    # converting again -> 409 with the existing id
    again = await _convert(ww, ww.w.a2, msg["id"])
    assert again.status_code == 409 and again.json()["code"] == "conflict"
    assert wi["id"] in again.json()["detail"]
    assert len(ww.plane.projects[ww.pw.plane_project_a]) == 1


async def test_convert_message_events(ww: WiWorld) -> None:
    from fastapi import FastAPI
    from ws_client import WsClient

    app: FastAPI = ww.client.app  # type: ignore[attr-defined]
    msg = await ww.msg(ww.w.a2)
    token = ww.w.a1["Authorization"].removeprefix("Bearer ")
    async with WsClient(app) as ws:
        await ws.send({"type": "auth", "token": token})
        await ws.recv_type("auth.ok")
        r = await _convert(ww, ww.w.a2, msg["id"])
        assert r.status_code == 201
        upd = await ws.recv_type("message.updated")
        assert upd["data"]["work_item"]["id"] == r.json()["id"]
        wiu = await ws.recv_type("work_item.updated")
        assert wiu["data"]["id"] == r.json()["id"]


async def test_plane_failure_persists_nothing(ww: WiWorld) -> None:
    msg = await ww.msg(ww.w.a2)
    ww.plane.fail_writes[("POST", "work-items")] = 503
    r = await _convert(ww, ww.w.a2, msg["id"])
    assert r.status_code == 502 and r.json()["code"] == "plane_unavailable"
    ww.plane.fail_writes[("POST", "work-items")] = 400
    r = await ww.bug(ww.w.a2)
    assert r.status_code == 502 and r.json()["code"] == "plane_rejected"
    assert (await ww.sql("SELECT count(*) FROM work_items"))[0][0] == 0
    assert (await ww.sql("SELECT work_item_id FROM messages WHERE id = :i", i=msg["id"]))[0][
        0
    ] is None
    # the message can still be converted once Plane is back
    ww.plane.fail_writes.clear()
    assert (await _convert(ww, ww.w.a2, msg["id"])).status_code == 201


async def test_local_only_paths(ww: WiWorld) -> None:
    msg = await ww.msg(ww.w.a2)
    r = await _convert(ww, ww.w.a2, msg["id"], create_in_plane=False)
    assert r.status_code == 201
    wi = r.json()
    assert wi["live_status"] == "local_only" and wi["plane_issue_id"] is None
    assert wi["plane_url"] is None and wi["state_group"] == "backlog"
    assert not ww.plane.writes
    # unlinked project (space B project has no Plane project) -> local_only too
    r = await ww.bug(ww.w.b1, ww.w.proj_b)
    assert r.status_code == 201 and r.json()["live_status"] == "local_only"
    # local state change
    r = await ww.call(
        "PATCH", f"/v1/work-items/{wi['id']}", ww.w.a2, json={"state_group": "completed"}
    )
    assert r.status_code == 200 and r.json()["state_group"] == "completed"
    r = await ww.call("PATCH", f"/v1/work-items/{wi['id']}", ww.w.a2, json={"state_id": "x"})
    assert r.status_code == 422
    # general channel messages cannot be converted (no project)
    gm = await ww.msg(ww.w.a2, ww.channels[f"general-{ww.w.space_a}"])
    assert (await _convert(ww, ww.w.a2, gm["id"])).status_code == 422


# ---- bug report form ------------------------------------------------------------------


async def test_bug_report_with_media_and_relations(ww: WiWorld) -> None:
    first = await ww.bug_ok(ww.w.a2, title="Blocker")
    a = await ww.upload(ww.w.a2)  # private upload gets bound to the space
    v = await ww.voice(ww.w.a2, space_id=ww.w.space_a)
    wi = await ww.bug_ok(
        ww.w.a2,
        title="Crash <b>now</b>",
        description="line1\n\nline2",
        repro_steps="1. open\n2. <img src=x>",
        attachment_ids=[a["id"]],
        voice_id=v["id"],
        blocked_by_ids=[first["id"]],
    )
    assert [x["id"] for x in wi["attachments"]] == [a["id"]] and wi["voice"]["id"] == v["id"]
    assert [x["id"] for x in wi["blocked_by"]] == [first["id"]]
    create = [w for w in ww.plane.writes if w[1] == "work-items"][-1][2]
    html = create["description_html"]
    assert "1 attachment(s) in TeamHub" in html and "<img" not in html and "&lt;img" in html
    assert "Steps to reproduce" in html and "https://" not in html.split("Reported")[0]
    assert ww.plane.relations and ww.plane.relations[0][1] == "blocked_by"
    # the other side sees it as "blocks"
    other = (await ww.call("GET", f"/v1/work-items/{first['id']}", ww.w.a2)).json()
    assert [x["id"] for x in other["blocks"]] == [wi["id"]]
    # reusing the linked attachment, another space's upload or a viewer -> rejected
    b_up = await ww.upload(ww.w.b1, space_id=ww.w.space_b)
    for bad in (a["id"], b_up["id"]):
        r = await ww.bug(ww.w.a2, attachment_ids=[bad])
        assert r.status_code == 422
    # unknown / foreign blocker -> 404
    assert (await ww.bug(ww.w.a2, blocked_by_ids=[random_id()])).status_code == 404
    other_space = await ww.bug_ok(ww.w.b1, ww.w.proj_b)
    assert (await ww.bug(ww.w.a2, blocked_by_ids=[other_space["id"]])).status_code == 404


async def test_bug_report_roles_and_hidden_project(ww: WiWorld) -> None:
    assert (await ww.bug(ww.w.a3)).status_code == 403  # viewer
    assert (await ww.bug(ww.w.b1)).status_code == 404  # other space
    assert (await ww.bug(ww.w.a2, ww.w.proj_a_hidden)).status_code == 404  # hidden
    assert (await ww.bug(ww.w.a1, ww.w.proj_a_hidden)).status_code == 201
    assert (await ww.bug(ww.w.a2, random_id())).status_code == 404
    r = await ww.bug(ww.w.a2, assignee_id=ww.w.user_ids[B1])
    assert r.status_code == 422  # not a member of this space
    r = await ww.bug(ww.w.a2, ww.w.proj_a_hidden)
    assert r.status_code == 404


# ---- read -----------------------------------------------------------------------------


async def test_list_filters_and_stale(ww: WiWorld) -> None:
    mine = await ww.bug_ok(ww.w.a2, assignee_id=ww.w.user_ids[A2], title="mine")
    await ww.bug_ok(ww.w.a2, title="task", kind="task")
    base = f"/v1/projects/{ww.w.proj_a}/work-items"
    r = (await ww.call("GET", base, ww.w.a3)).json()
    assert len(r["items"]) == 2 and r["next_cursor"] is None
    only = (await ww.call("GET", base + "?kind=task", ww.w.a3)).json()["items"]
    assert [i["kind"] for i in only] == ["task"]
    me = (await ww.call("GET", base + "?assignee=me", ww.w.a2)).json()["items"]
    assert [i["id"] for i in me] == [mine["id"]]
    assert (await ww.call("GET", base + "?state_group=completed", ww.w.a2)).json()["items"] == []
    assert (
        len((await ww.call("GET", base + "?state_group=unstarted", ww.w.a2)).json()["items"]) == 2
    )
    page = (await ww.call("GET", base + "?limit=1", ww.w.a2)).json()
    assert len(page["items"]) == 1 and page["next_cursor"]
    assert (await ww.call("GET", base + "?state_group=bogus", ww.w.a2)).status_code == 400
    assert (await ww.call("GET", base, ww.w.b1)).status_code == 404
    assert (
        await ww.call("GET", f"/v1/projects/{ww.w.proj_a_hidden}/work-items", ww.w.a2)
    ).status_code == 404
    await ww.sql("UPDATE issue_cache SET synced_at = now() - interval '1 hour'")
    got = (await ww.call("GET", f"/v1/work-items/{mine['id']}", ww.w.a2)).json()
    assert got["live_status"] == "stale"


# ---- update ---------------------------------------------------------------------------


async def test_update_pushes_to_plane_and_handover(
    ww: WiWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(hooks, "on_work_item_assigned", lambda *a, **kw: calls.append(a))
    wi = await ww.bug_ok(ww.w.a2, assignee_id=ww.w.user_ids[A1])
    calls.clear()
    url = f"/v1/work-items/{wi['id']}"
    r = await ww.call(
        "PATCH",
        url,
        ww.w.a2,
        json={
            "priority": "urgent",
            "state_group": "completed",
            "title": "New <title>",
            "due_date": "2026-12-24",
            "assignee_id": ww.w.user_ids[A2],
            "handover_note": "see logs",
        },
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["state_group"] == "completed" and out["state_name"] == "Done"
    assert out["priority"] == "urgent" and out["title"] == "New <title>"
    assert out["due_date"] == "2026-12-24" and out["assignee"]["id"] == ww.w.user_ids[A2]
    assert out["labels"].count("Bug") == 1 and "\U0001f464 a2" in out["labels"]
    assert "\U0001f464 a1" not in out["labels"]
    patch = [w for w in ww.plane.writes if w[0] == "PATCH"][-1][2]
    assert patch["priority"] == "urgent" and patch["target_date"] == "2026-12-24"
    assert len(calls) == 1
    work_item, from_user, to_user, handover = calls[0]
    assert from_user.id == uuid.UUID(ww.w.user_ids[A1]) and to_user.name == "a2"
    assert handover.note == "see logs"
    rows = await ww.sql("SELECT note FROM handover_notes")
    assert rows[0][0] == "see logs"
    # handover without an assignee change, or to a non-member -> 422
    for body in (
        {"handover_note": "x"},
        {"assignee_id": ww.w.user_ids[B1]},
        {"state_id": str(uuid.uuid4())},
        {"state_group": "nope"},
    ):
        assert (await ww.call("PATCH", url, ww.w.a2, json=body)).status_code == 422, body


async def test_update_plane_failure_changes_nothing(ww: WiWorld) -> None:
    wi = await ww.bug_ok(ww.w.a2, title="keep")
    ww.plane.fail_writes[("PATCH", "item")] = 503
    r = await ww.call("PATCH", f"/v1/work-items/{wi['id']}", ww.w.a2, json={"title": "changed"})
    assert r.status_code == 502 and r.json()["code"] == "plane_unavailable"
    assert (await ww.sql("SELECT title FROM work_items"))[0][0] == "keep"


async def test_update_roles_and_tenancy(ww: WiWorld) -> None:
    wi = await ww.bug_ok(ww.w.a2)
    url = f"/v1/work-items/{wi['id']}"
    assert (await ww.call("PATCH", url, ww.w.a3, json={"title": "x"})).status_code == 403
    cross = await ww.call("PATCH", url, ww.w.b1, json={"title": "x"})
    rnd = await ww.call("PATCH", f"/v1/work-items/{random_id()}", ww.w.b1, json={"title": "x"})
    assert cross.status_code == 404 and _no_rid(cross.json()) == _no_rid(rnd.json())
    hidden = await ww.bug_ok(ww.w.a1, ww.w.proj_a_hidden)
    assert (await ww.call("GET", f"/v1/work-items/{hidden['id']}", ww.w.a2)).status_code == 404
    assert (await ww.call("GET", f"/v1/work-items/{hidden['id']}", ww.w.a1)).status_code == 200
    assert (await ww.call("GET", url, ww.w.b1)).status_code == 404
    assert (await ww.call("GET", url, ww.w.a3)).status_code == 200  # viewers read


# ---- comments -------------------------------------------------------------------------


async def test_comments(ww: WiWorld) -> None:
    wi = await ww.bug_ok(ww.w.a2)
    url = f"/v1/work-items/{wi['id']}/comments"
    a = await ww.upload(ww.w.a1, space_id=ww.w.space_a)
    r = await ww.call("POST", url, ww.w.a1, json={"body": XSS, "attachment_ids": [a["id"]]})
    assert r.status_code == 201, r.text
    c = r.json()
    assert c["plane_comment_id"] and c["author"]["name"] == "a1"
    assert [x["id"] for x in c["attachments"]] == [a["id"]]
    (plane_comment,) = list(ww.plane.comments.values())[0]
    html = plane_comment["comment_html"]
    assert "<script>" not in html and "&lt;script&gt;" in html and "1 attachment(s)" in html
    listed = (await ww.call("GET", url, ww.w.a3)).json()
    assert [i["id"] for i in listed["items"]] == [c["id"]] and listed["next_cursor"] is None
    assert (await ww.call("POST", url, ww.w.a1, json={})).status_code == 422
    assert (await ww.call("POST", url, ww.w.a3, json={"body": "x"})).status_code == 403
    assert (await ww.call("POST", url, ww.w.b1, json={"body": "x"})).status_code == 404
    assert (await ww.call("GET", url, ww.w.b1)).status_code == 404
    ww.plane.fail_writes[("POST", "comments")] = 503
    assert (await ww.call("POST", url, ww.w.a1, json={"body": "y"})).status_code == 502
    assert (await ww.sql("SELECT count(*) FROM work_item_comments"))[0][0] == 1
    # local-only item: stored without Plane
    local = await ww.bug_ok(ww.w.a2, create_in_plane=False)
    r = await ww.call(
        "POST", f"/v1/work-items/{local['id']}/comments", ww.w.a2, json={"body": "hi"}
    )
    assert r.status_code == 201 and r.json()["plane_comment_id"] is None


# ---- relations ------------------------------------------------------------------------


async def test_relations(ww: WiWorld) -> None:
    a = await ww.bug_ok(ww.w.a2, title="A")
    b = await ww.bug_ok(ww.w.a2, title="B")
    foreign = await ww.bug_ok(ww.w.b1, ww.w.proj_b)
    url = f"/v1/work-items/{a['id']}/relations"
    r = await ww.call("POST", url, ww.w.a2, json={"type": "blocks", "work_item_id": b["id"]})
    assert r.status_code == 201, r.text
    assert [x["id"] for x in r.json()["blocks"]] == [b["id"]]
    assert ww.plane.relations[-1][1] == "blocking"
    # same fact in the other form, and the exact duplicate -> 409
    rev = f"/v1/work-items/{b['id']}/relations"
    assert (
        await ww.call("POST", rev, ww.w.a2, json={"type": "blocked_by", "work_item_id": a["id"]})
    ).status_code == 409
    assert (
        await ww.call("POST", url, ww.w.a2, json={"type": "blocks", "work_item_id": b["id"]})
    ).status_code == 409
    assert (
        await ww.call("POST", url, ww.w.a2, json={"type": "blocks", "work_item_id": a["id"]})
    ).status_code == 400
    cross = await ww.call(
        "POST", url, ww.w.a2, json={"type": "blocks", "work_item_id": foreign["id"]}
    )
    rnd = await ww.call("POST", url, ww.w.a2, json={"type": "blocks", "work_item_id": random_id()})
    assert cross.status_code == 404 and _no_rid(cross.json()) == _no_rid(rnd.json())
    assert (
        await ww.call("POST", url, ww.w.a3, json={"type": "blocks", "work_item_id": b["id"]})
    ).status_code == 403
    assert (
        await ww.call("POST", url, ww.w.b1, json={"type": "blocks", "work_item_id": b["id"]})
    ).status_code == 404
    hid = await ww.bug_ok(ww.w.a1, ww.w.proj_a_hidden)
    assert (
        await ww.call("POST", url, ww.w.a2, json={"type": "blocks", "work_item_id": hid["id"]})
    ).status_code == 404
    ww.plane.fail_writes[("POST", "relations")] = 503
    c = await ww.bug_ok(ww.w.a2, title="C")
    r = await ww.call("POST", url, ww.w.a2, json={"type": "blocks", "work_item_id": c["id"]})
    assert r.status_code == 502
    # remove: local only
    assert (await ww.call("DELETE", f"{url}/{b['id']}", ww.w.a3)).status_code == 403
    assert (await ww.call("DELETE", f"{url}/{b['id']}", ww.w.b1)).status_code == 404
    assert (await ww.call("DELETE", f"{url}/{b['id']}", ww.w.a2)).status_code == 204
    assert (await ww.call("DELETE", f"{url}/{b['id']}", ww.w.a2)).status_code == 404
    assert (await ww.sql("SELECT count(*) FROM work_item_relations"))[0][0] == 0


async def test_plane_payload_is_json_serialisable(ww: WiWorld) -> None:
    await ww.bug_ok(ww.w.a2)
    assert all(json.dumps(w[2]) for w in ww.plane.writes)
    assert A3 and A1
