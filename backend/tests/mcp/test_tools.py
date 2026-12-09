"""The 10 MCP tools: happy paths, tenancy, roles, audit/events, rate limit."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

import pytest
from mcp_helpers import McpWorld
from tenancy_helpers import A1, A2, A3, B1
from wi_helpers import WiWorld

from app.mcp import server as mcp_server


def _digest(args: dict[str, Any]) -> str:
    canonical = json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


async def _tok(mw: McpWorld, who: dict[str, str]) -> str:
    return await mw.token_for(who)


def _ids(items: list[dict[str, Any]]) -> set[str]:
    return {i["id"] for i in items}


# ---- reads ----------------------------------------------------------------------------


async def test_list_projects_respects_visibility(mw: McpWorld) -> None:
    w = mw.w
    member = await mw.call(await _tok(mw, w.a2), "list_projects")
    assert not member.is_error
    assert _ids(member.data["items"]) == {w.proj_a}  # hidden project not listed
    admin = await mw.call(await _tok(mw, w.a1), "list_projects")
    assert _ids(admin.data["items"]) == {w.proj_a, w.proj_a_hidden}
    other = await mw.call(await _tok(mw, w.b1), "list_projects")
    assert _ids(other.data["items"]) == {w.proj_b}
    assert "phone" not in json.dumps(admin.data)


async def test_get_progress_project_and_space(mw: McpWorld) -> None:
    w = mw.w
    t = await _tok(mw, w.a3)  # viewers may read progress
    p = await mw.call(t, "get_progress", project_id=w.proj_a)
    assert not p.is_error and p.data["project_id"] == w.proj_a
    s = await mw.call(t, "get_progress", space_id=w.space_a)
    assert not s.is_error and s.data["space_id"] == w.space_a
    both = await mw.call(t, "get_progress", space_id=w.space_a, project_id=w.proj_a)
    assert both.code == "validation_error"
    none = await mw.call(t, "get_progress")
    assert none.code == "validation_error"


async def test_list_messages_and_before(mw: McpWorld, ww: WiWorld) -> None:
    ch = ww.ch_a
    m1 = await ww.msg(mw.w.a1, ch, "first")
    m2 = await ww.msg(mw.w.a1, ch, "second")
    m3 = await ww.msg(mw.w.a1, ch, "third")
    t = await _tok(mw, mw.w.a3)
    r = await mw.call(t, "list_messages", channel_id=ch)
    assert [m["body"] for m in r.data["items"]] == ["third", "second", "first"]
    assert all("attachments" not in m and "voice" not in m for m in r.data["items"])
    older = await mw.call(t, "list_messages", channel_id=ch, before=m3["id"], limit=1)
    assert [m["id"] for m in older.data["items"]] == [m2["id"]]
    assert older.data["next_cursor"] is not None
    bad = await mw.call(t, "list_messages", channel_id=ch, before=str(uuid.uuid4()))
    assert bad.code == "not_found"
    _ = m1


async def test_list_bug_reports(mw: McpWorld, ww: WiWorld) -> None:
    bug = await ww.bug_ok(mw.w.a1, title="Crash on save")
    t = await _tok(mw, mw.w.a3)
    r = await mw.call(t, "list_bug_reports", project_id=mw.w.proj_a)
    assert [i["id"] for i in r.data["items"]] == [bug["id"]]
    assert r.data["items"][0]["kind"] == "bug"
    done = await mw.call(t, "list_bug_reports", project_id=mw.w.proj_a, state_group="completed")
    assert done.data["items"] == []


async def test_weekly_digest(mw: McpWorld) -> None:
    w = mw.w
    ok = await mw.call(await _tok(mw, w.a2), "weekly_digest", space_id=w.space_a)
    assert not ok.is_error and ok.data["space_id"] == w.space_a
    bad = await mw.call(
        await _tok(mw, w.a2), "weekly_digest", space_id=w.space_a, week_of="2026-11-17"
    )
    assert bad.code == "validation_error"  # 2026-11-17 is a Tuesday
    monday = await mw.call(
        await _tok(mw, w.a2), "weekly_digest", space_id=w.space_a, week_of="2026-11-16"
    )
    assert not monday.is_error


# ---- writes ---------------------------------------------------------------------------


async def test_post_message_marks_via_and_is_visible_in_rest(mw: McpWorld, ww: WiWorld) -> None:
    t = await _tok(mw, mw.w.a2)
    r = await mw.call(t, "post_message", channel_id=ww.ch_a, body="hello from claude")
    assert not r.is_error and r.data["body"] == "hello from claude"
    assert r.data["author"]["id"] == mw.uid(A2)
    (row,) = await mw.sql("SELECT via, author_id FROM messages WHERE id = :i", i=r.data["id"])
    assert row[0] == "mcp"
    rest = await mw.w.call("GET", f"/v1/channels/{ww.ch_a}/messages", mw.w.a1)
    assert "hello from claude" in rest.text
    # app-posted messages carry no marker
    rest_msg = await ww.msg(mw.w.a1, ww.ch_a, "plain")
    (plain,) = await mw.sql("SELECT via FROM messages WHERE id = :i", i=rest_msg["id"])
    assert plain[0] is None


async def test_reply(mw: McpWorld, ww: WiWorld) -> None:
    parent = await ww.msg(mw.w.a1, ww.ch_a, "question?")
    t = await _tok(mw, mw.w.a2)
    r = await mw.call(t, "reply", message_id=parent["id"], body="answer")
    assert not r.is_error and r.data["parent_id"] == parent["id"]
    (row,) = await mw.sql("SELECT via FROM messages WHERE id = :i", i=r.data["id"])
    assert row[0] == "mcp"


async def test_create_task_assign_and_update_status(mw: McpWorld, ww: WiWorld) -> None:
    msg = await ww.msg(mw.w.a1, ww.ch_a, "Login is broken on iOS")
    t = await _tok(mw, mw.w.a2)
    wi = await mw.call(
        t, "create_task_from_message", message_id=msg["id"], kind="bug", priority="high"
    )
    assert not wi.is_error, wi.data
    assert wi.data["title"] == "Login is broken on iOS" and wi.data["kind"] == "bug"
    assert wi.data["source_message_id"] == msg["id"]
    again = await mw.call(t, "create_task_from_message", message_id=msg["id"], kind="bug")
    assert again.code == "conflict"

    assigned = await mw.call(
        t,
        "assign_task",
        work_item_id=wi.data["id"],
        assignee_id=mw.uid(A1),
        handover_note="ping me",
    )
    assert not assigned.is_error, assigned.data
    assert assigned.data["assignee"]["id"] == mw.uid(A1)

    moved = await mw.call(t, "update_status", work_item_id=wi.data["id"], state_group="completed")
    assert not moved.is_error, moved.data
    assert moved.data["state_group"] == "completed"
    bad = await mw.call(t, "update_status", work_item_id=wi.data["id"], state_group="nonsense")
    assert bad.code == "validation_error"


# ---- tenancy: cross-space and hidden ids are "not_found" -------------------------------


async def test_cross_space_ids_are_not_found_for_every_tool(mw: McpWorld, ww: WiWorld) -> None:
    w = mw.w
    b_msg = await ww.msg(w.b1, ww.channels[w.proj_b], "b secret")
    b_item = await ww.bug_ok(w.b1, project=w.proj_b, create_in_plane=False, title="B bug")
    t = await _tok(mw, w.a1)  # admin of A, outsider in B
    cases: list[tuple[str, dict[str, Any]]] = [
        ("get_progress", {"project_id": w.proj_b}),
        ("get_progress", {"space_id": w.space_b}),
        ("list_messages", {"channel_id": ww.channels[w.proj_b]}),
        ("post_message", {"channel_id": ww.channels[w.proj_b], "body": "x"}),
        ("reply", {"message_id": b_msg["id"], "body": "x"}),
        ("list_bug_reports", {"project_id": w.proj_b}),
        ("create_task_from_message", {"message_id": b_msg["id"], "kind": "task"}),
        ("assign_task", {"work_item_id": b_item["id"], "assignee_id": mw.uid(A1)}),
        ("update_status", {"work_item_id": b_item["id"], "state_group": "started"}),
        ("weekly_digest", {"space_id": w.space_b}),
        ("list_messages", {"channel_id": str(uuid.uuid4())}),  # unknown id: identical answer
    ]
    answers = []
    for tool, args in cases:
        r = await mw.call(t, tool, **args)
        assert r.is_error and r.code == "not_found", (tool, r.data)
        answers.append(r.data)
    assert all(a == answers[0] for a in answers)
    # nothing leaked into space B's event feed
    assert (
        await mw.sql("SELECT 1 FROM events WHERE space_id = :s AND source = 'mcp'", s=w.space_b)
        == []
    )
    # and nothing was changed
    (row,) = await mw.sql(
        "SELECT count(*) FROM messages WHERE channel_id = :c", c=ww.channels[w.proj_b]
    )
    assert row[0] == 1


async def test_hidden_project_is_not_found_for_non_members(mw: McpWorld, ww: WiWorld) -> None:
    w = mw.w
    t = await _tok(mw, w.a2)
    hidden_ch = ww.channels[w.proj_a_hidden]
    for tool, args in (
        ("get_progress", {"project_id": w.proj_a_hidden}),
        ("list_messages", {"channel_id": hidden_ch}),
        ("post_message", {"channel_id": hidden_ch, "body": "x"}),
        ("list_bug_reports", {"project_id": w.proj_a_hidden}),
    ):
        r = await mw.call(t, tool, **args)
        assert r.code == "not_found", tool


# ---- roles ----------------------------------------------------------------------------


async def test_viewer_write_tools_are_forbidden_role(mw: McpWorld, ww: WiWorld) -> None:
    w = mw.w
    msg = await ww.msg(w.a1, ww.ch_a, "hello")
    item = await ww.bug_ok(w.a1, title="b")
    t = await _tok(mw, w.a3)
    for tool, args in (
        ("post_message", {"channel_id": ww.ch_a, "body": "x"}),
        ("reply", {"message_id": msg["id"], "body": "x"}),
        ("create_task_from_message", {"message_id": msg["id"], "kind": "task"}),
        ("assign_task", {"work_item_id": item["id"], "assignee_id": mw.uid(A1)}),
        ("update_status", {"work_item_id": item["id"], "state_group": "started"}),
        ("weekly_digest", {"space_id": w.space_a}),
    ):
        r = await mw.call(t, tool, **args)
        assert r.is_error and r.code == "forbidden_role", (tool, r.data)
    # forbidden calls are still audited and appear in the (known) space feed
    rows = await mw.sql("SELECT error_code FROM audit_log WHERE user_id = :u", u=mw.uid(A3))
    assert {r[0] for r in rows} == {"forbidden_role"} and len(rows) == 6
    ev = await mw.sql(
        "SELECT count(*) FROM events WHERE space_id = :s AND source = 'mcp'", s=w.space_a
    )
    assert ev[0][0] == 6


# ---- audit & events -------------------------------------------------------------------


async def test_audit_and_event_rows_hold_no_secrets(mw: McpWorld, ww: WiWorld) -> None:
    created = await mw.make_token(mw.w.a2)
    token = created["token"]
    secret_body = "TOP-SECRET-BODY-TEXT"
    args = {"channel_id": ww.ch_a, "body": secret_body}
    ok = await mw.call(token, "post_message", **args)
    assert not ok.is_error
    (audit,) = await mw.sql(
        "SELECT user_id, token_id, tool, args_digest, outcome, error_code FROM audit_log"
    )
    assert str(audit[0]) == mw.uid(A2) and str(audit[1]) == created["id"]
    assert audit[2] == "post_message" and audit[4] == "ok" and audit[5] is None
    assert audit[3] == _digest({"channel_id": ww.ch_a, "body": secret_body})
    (event,) = await mw.sql(
        "SELECT source, type, summary, payload::text FROM events WHERE source = 'mcp'"
    )
    assert event[0] == "mcp" and event[1] == "post_message"
    json_payload = json.loads(event[3])
    assert json_payload == {"tool": "post_message", "outcome": "ok"}
    blob = " ".join(str(c) for r in await mw.sql("SELECT * FROM audit_log") for c in r)
    blob += " ".join(str(c) for c in event)
    assert secret_body not in blob and token not in blob and token[9:] not in blob

    # an error call
    err = await mw.call(token, "post_message", channel_id=str(uuid.uuid4()), body=secret_body)
    assert err.code == "not_found"
    rows = await mw.sql("SELECT outcome, error_code FROM audit_log ORDER BY created_at")
    assert [tuple(r) for r in rows] == [("ok", None), ("error", "not_found")]
    # validation failures are audited too
    inv = await mw.call(token, "post_message", channel_id=ww.ch_a)
    assert inv.code == "validation_error"
    (n,) = await mw.sql("SELECT count(*) FROM audit_log WHERE error_code = 'validation_error'")
    assert n[0] == 1


async def test_events_feed_shows_mcp_calls(mw: McpWorld, ww: WiWorld) -> None:
    await mw.call(await _tok(mw, mw.w.a2), "list_messages", channel_id=ww.ch_a)
    r = await mw.w.call("GET", f"/v1/spaces/{mw.w.space_a}/events?source=mcp", mw.w.a2)
    assert r.status_code == 200
    items = r.json()["items"]
    assert [i["type"] for i in items] == ["list_messages"]


# ---- rate limit -----------------------------------------------------------------------


async def test_per_token_rate_limit(mw: McpWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "RATE_LIMIT_PER_MINUTE", 3)
    t1 = await _tok(mw, mw.w.a1)
    t2 = await _tok(mw, mw.w.a2)
    for _ in range(3):
        assert not (await mw.call(t1, "list_projects")).is_error
    limited = await mw.call(t1, "list_projects")
    assert limited.is_error and limited.code == "rate_limited"
    assert not (await mw.call(t2, "list_projects")).is_error  # other token unaffected


async def test_unknown_tool_is_an_error_result(mw: McpWorld) -> None:
    r = await mw.call(await _tok(mw, mw.w.a1), "drop_database")
    assert r.is_error and r.code == "not_found"
    _ = (A3, B1)
