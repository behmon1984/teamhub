from __future__ import annotations

import uuid
from typing import Any

from msg_helpers import MsgWorld
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from tenancy_helpers import A2, strip_volatile


async def _sql(db_url: str, stmt: str, **params: Any) -> None:
    engine = create_async_engine(db_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(stmt), params)
    finally:
        await engine.dispose()


async def _list(mw: MsgWorld, who: dict[str, str], channel: str, qs: str = "") -> dict[str, Any]:
    r = await mw.w.call("GET", f"/v1/channels/{channel}/messages{qs}", who)
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


# ---- channels -------------------------------------------------------------------------


async def test_channel_lifecycle_and_visibility(mw: MsgWorld) -> None:
    w = mw.w
    r = await w.call("GET", f"/v1/spaces/{w.space_a}/channels", w.a1)
    items = r.json()["items"]
    assert [i["kind"] for i in items] == ["general", "project", "project"]
    assert {i["name"] for i in items} == {"General", "Open A", "Secret A"}
    # a2 is not on the hidden project: its channel is invisible.
    r = await w.call("GET", f"/v1/spaces/{w.space_a}/channels", w.a2)
    assert {i["id"] for i in r.json()["items"]} == {mw.gen_a, mw.proj_a_ch}
    # viewers may read.
    r = await w.call("GET", f"/v1/spaces/{w.space_a}/channels", w.a3)
    assert r.status_code == 200 and len(r.json()["items"]) == 2
    # space B never shows A's channels.
    r = await w.call("GET", f"/v1/spaces/{w.space_b}/channels", w.b1)
    assert {i["id"] for i in r.json()["items"]} == {mw.gen_b, mw.proj_b_ch}


async def test_list_channels_cross_space_404(mw: MsgWorld) -> None:
    w = mw.w
    cross = await w.call("GET", f"/v1/spaces/{w.space_a}/channels", w.b1)
    rand = await w.call("GET", f"/v1/spaces/{uuid.uuid4()}/channels", w.b1)
    assert cross.status_code == rand.status_code == 404
    assert strip_volatile(cross.json()) == strip_volatile(rand.json())
    assert (await w.call("GET", f"/v1/spaces/{w.space_a}/channels", None)).status_code == 401


async def test_archived_and_deleted_project_channels(mw: MsgWorld) -> None:
    w = mw.w
    await mw.post_ok(w.a2, mw.proj_a_ch, "before")
    await _sql(w.db_url, "UPDATE projects SET is_archived = true WHERE id = :p", p=w.proj_a)
    assert (await _list(mw, w.a2, mw.proj_a_ch))["items"][0]["body"] == "before"
    r = await mw.post(w.a2, mw.proj_a_ch, "after")
    assert r.status_code == 409 and r.json()["code"] == "conflict"
    await _sql(w.db_url, "UPDATE projects SET deleted_at = now() WHERE id = :p", p=w.proj_a)
    r = await w.call("GET", f"/v1/channels/{mw.proj_a_ch}/messages", w.a2)
    assert r.status_code == 404
    r = await w.call("GET", f"/v1/spaces/{w.space_a}/channels", w.a2)
    assert {i["id"] for i in r.json()["items"]} == {mw.gen_a}


# ---- tenancy / IDOR -------------------------------------------------------------------


async def test_every_message_route_cross_space_404(mw: MsgWorld) -> None:
    w = mw.w
    msg = await mw.post_ok(w.a1, mw.gen_a, "secret")
    ghost = str(uuid.uuid4())
    for ch_real, ch_rand in ((mw.gen_a, ghost), (mw.proj_a_ch, ghost), (mw.hidden_ch, ghost)):
        for method, tmpl, body in (
            ("GET", "/v1/channels/{}/messages", None),
            ("POST", "/v1/channels/{}/messages", {"body": "x"}),
            ("POST", "/v1/channels/{}/read", {"last_read_message_id": msg["id"]}),
        ):
            kw = {"json": body} if body else {}
            a = await w.call(method, tmpl.format(ch_real), w.b1, **kw)
            b = await w.call(method, tmpl.format(ch_rand), w.b1, **kw)
            assert a.status_code == b.status_code == 404, (method, tmpl, a.text)
            assert strip_volatile(a.json()) == strip_volatile(b.json())
    for method, body in (("PATCH", {"body": "pwn"}), ("DELETE", None)):
        kw = {"json": body} if body else {}
        a = await w.call(method, f"/v1/messages/{msg['id']}", w.b1, **kw)
        b = await w.call(method, f"/v1/messages/{ghost}", w.b1, **kw)
        assert a.status_code == b.status_code == 404
        assert strip_volatile(a.json()) == strip_volatile(b.json())
    # nothing changed
    assert (await _list(mw, w.a1, mw.gen_a))["items"][0]["body"] == "secret"
    # B's unread view never includes A's channels.
    r = await w.call("GET", "/v1/unread", w.b1)
    assert {c["channel_id"] for c in r.json()["channels"]} == {mw.gen_b, mw.proj_b_ch}


async def test_hidden_project_channel_invisible_to_non_project_member(mw: MsgWorld) -> None:
    w = mw.w
    msg = await mw.post_ok(w.a1, mw.hidden_ch, "for a1 only")
    ghost = str(uuid.uuid4())
    for ch in (mw.hidden_ch, ghost):
        r = await w.call("GET", f"/v1/channels/{ch}/messages", w.a2)
        assert r.status_code == 404
    r = await mw.post(w.a2, mw.hidden_ch)
    assert r.status_code == 404
    assert (
        await w.call("PATCH", f"/v1/messages/{msg['id']}", w.a2, json={"body": "x"})
    ).status_code == 404
    assert (await w.call("DELETE", f"/v1/messages/{msg['id']}", w.a2)).status_code == 404
    r = await w.call("GET", "/v1/unread", w.a2)
    assert mw.hidden_ch not in {c["channel_id"] for c in r.json()["channels"]}
    # superadmin sees it
    assert (
        await w.call("GET", f"/v1/channels/{mw.hidden_ch}/messages", w.admin)
    ).status_code == 200


# ---- roles / ownership ----------------------------------------------------------------


async def test_viewer_is_read_only(mw: MsgWorld) -> None:
    w = mw.w
    msg = await mw.post_ok(w.a2, mw.gen_a, "hello")
    r = await mw.post(w.a3, mw.gen_a)
    assert r.status_code == 403 and r.json()["code"] == "forbidden_role"
    assert (await _list(mw, w.a3, mw.gen_a))["items"][0]["id"] == msg["id"]
    for method, kw in (("PATCH", {"json": {"body": "x"}}), ("DELETE", {})):
        r = await w.call(method, f"/v1/messages/{msg['id']}", w.a3, **kw)
        assert r.status_code == 403 and r.json()["code"] == "forbidden_role"
    # viewers can still mark read
    r = await w.call(
        "POST", f"/v1/channels/{mw.gen_a}/read", w.a3, json={"last_read_message_id": msg["id"]}
    )
    assert r.status_code == 200


async def test_edit_and_delete_rules(mw: MsgWorld) -> None:
    w = mw.w
    m = await mw.post_ok(w.a2, mw.gen_a, "original")
    url = f"/v1/messages/{m['id']}"
    # another member (non-admin is impossible here: a1 is admin) -> use a different author
    other = await mw.post_ok(w.a1, mw.gen_a, "admin msg")
    r = await w.call("PATCH", f"/v1/messages/{other['id']}", w.a2, json={"body": "x"})
    assert r.status_code == 403 and r.json()["code"] == "forbidden_role"
    r = await w.call("DELETE", f"/v1/messages/{other['id']}", w.a2)
    assert r.status_code == 403
    # author edits
    r = await w.call("PATCH", url, w.a2, json={"body": "edited"})
    assert r.status_code == 200 and r.json()["body"] == "edited" and r.json()["edited_at"]
    assert (await w.call("PATCH", url, w.a2, json={"body": "  "})).status_code == 422
    # space admin may delete someone else's message; tombstone remains
    assert (await w.call("DELETE", url, w.a1)).status_code == 204
    items = (await _list(mw, w.a2, mw.gen_a))["items"]
    tomb = next(i for i in items if i["id"] == m["id"])
    assert tomb["deleted"] is True and tomb["body"] == "" and tomb["mentions"] == []
    assert (await w.call("DELETE", url, w.a2)).status_code == 204  # idempotent
    assert (await w.call("PATCH", url, w.a2, json={"body": "zombie"})).status_code == 404
    # superadmin may delete too
    assert (await w.call("DELETE", f"/v1/messages/{other['id']}", w.admin)).status_code == 204


# ---- posting --------------------------------------------------------------------------


async def test_post_validation(mw: MsgWorld) -> None:
    w = mw.w
    assert (await mw.post(w.a2, mw.gen_a, "")).status_code == 422
    assert (await mw.post(w.a2, mw.gen_a, "   ")).status_code == 422
    assert (await mw.post(w.a2, mw.gen_a, "x" * 10001)).status_code == 422
    assert (await mw.post(w.a2, mw.gen_a, "x" * 10000)).status_code == 201
    ids = [str(uuid.uuid4()) for _ in range(11)]
    assert (await mw.post(w.a2, mw.gen_a, "x", attachment_ids=ids)).status_code == 422
    assert (await mw.post(w.a2, mw.gen_a, "x", kind="nope")).status_code == 422
    assert (await mw.post(w.a2, mw.gen_a, "x", surprise=1)).status_code == 422
    for kind in ("chat", "task", "bug"):
        assert (await mw.post_ok(w.a2, mw.gen_a, "k", kind=kind))["kind"] == kind


async def test_media_is_rejected_until_t9(mw: MsgWorld) -> None:
    w = mw.w
    for extra in ({"attachment_ids": [str(uuid.uuid4())]}, {"voice_id": str(uuid.uuid4())}):
        r = await mw.post(w.a2, mw.gen_a, "", **extra)
        assert r.status_code == 422 and r.json()["code"] == "validation_error"
        r = await mw.post(w.a2, mw.gen_a, "with text", **extra)
        assert r.status_code == 422
    assert (await _list(mw, w.a2, mw.gen_a))["items"] == []
    m = await mw.post_ok(w.a2, mw.gen_a, "plain")
    assert m["attachments"] == [] and m["voice"] is None and m["work_item"] is None


async def test_client_id_idempotency(mw: MsgWorld) -> None:
    w = mw.w
    first = await mw.post(w.a2, mw.gen_a, "once", client_id="c-1")
    again = await mw.post(w.a2, mw.gen_a, "once (retry)", client_id="c-1")
    assert first.status_code == again.status_code == 201
    assert first.json()["id"] == again.json()["id"] and again.json()["body"] == "once"
    assert len((await _list(mw, w.a2, mw.gen_a))["items"]) == 1
    # the key is per author and per channel
    other = await mw.post_ok(w.a1, mw.gen_a, "mine", client_id="c-1")
    assert other["id"] != first.json()["id"]
    elsewhere = await mw.post_ok(w.a2, mw.proj_a_ch, "other channel", client_id="c-1")
    assert elsewhere["id"] != first.json()["id"]


async def test_thread_flattening(mw: MsgWorld) -> None:
    w = mw.w
    root = await mw.post_ok(w.a1, mw.gen_a, "root")
    r1 = await mw.post_ok(w.a2, mw.gen_a, "reply", parent_id=root["id"])
    r2 = await mw.post_ok(w.a1, mw.gen_a, "reply to reply", parent_id=r1["id"])
    assert r1["parent_id"] == root["id"] and r2["parent_id"] == root["id"]
    top = (await _list(mw, w.a1, mw.gen_a))["items"]
    assert [m["id"] for m in top] == [root["id"]] and top[0]["reply_count"] == 2
    thread = (await _list(mw, w.a1, mw.gen_a, f"?parent_id={root['id']}"))["items"]
    assert [m["id"] for m in thread] == [r2["id"], r1["id"]]
    # a parent from another channel is rejected, never leaked
    other = await mw.post_ok(w.a1, mw.proj_a_ch, "elsewhere")
    r = await mw.post(w.a2, mw.gen_a, "x", parent_id=other["id"])
    assert r.status_code == 422
    foreign = await mw.post_ok(w.b1, mw.gen_b, "b")
    r2_ = await mw.post(w.a2, mw.gen_a, "x", parent_id=foreign["id"])
    r3_ = await mw.post(w.a2, mw.gen_a, "x", parent_id=str(uuid.uuid4()))
    assert r2_.status_code == r3_.status_code == 422
    assert strip_volatile(r2_.json()) == strip_volatile(r3_.json())
    # deleted replies don't count
    await w.call("DELETE", f"/v1/messages/{r1['id']}", w.a2)
    assert (await _list(mw, w.a1, mw.gen_a))["items"][0]["reply_count"] == 1


async def test_mentions(mw: MsgWorld) -> None:
    w = mw.w
    a2 = w.user_ids[A2]
    m = await mw.post_ok(
        w.a1, mw.gen_a, "hey @a2", mentions=[{"user_id": a2, "offset": 4, "length": 3}]
    )
    assert m["mentions"] == [{"user_id": a2, "offset": 4, "length": 3}]
    # not a member of the space / unknown user / not on the hidden project: all the same 422
    b1_id = w.user_ids["09122000001"]
    bad = [b1_id, str(uuid.uuid4())]
    responses = [await mw.post(w.a1, mw.gen_a, "x", mentions=[{"user_id": u}]) for u in bad]
    responses.append(await mw.post(w.a1, mw.hidden_ch, "x", mentions=[{"user_id": a2}]))
    assert {r.status_code for r in responses} == {422}
    assert len({r.json()["detail"] for r in responses}) == 1
    # edit can replace mentions
    r = await w.call(
        "PATCH", f"/v1/messages/{m['id']}", w.a1, json={"body": "no mention", "mentions": []}
    )
    assert r.json()["mentions"] == []
    r = await w.call("GET", "/v1/unread", w.a2)
    entry = next(c for c in r.json()["channels"] if c["channel_id"] == mw.gen_a)
    assert entry["mention_count"] == 0 and entry["unread_count"] == 1


# ---- unread ---------------------------------------------------------------------------


async def test_unread_and_read_markers(mw: MsgWorld) -> None:
    w = mw.w
    m1 = await mw.post_ok(w.a1, mw.gen_a, "1", mentions=[{"user_id": w.user_ids[A2]}])
    m2 = await mw.post_ok(w.a1, mw.gen_a, "2")
    m3 = await mw.post_ok(w.a1, mw.gen_a, "3")
    await mw.post_ok(w.a2, mw.gen_a, "mine")  # own messages are never unread
    r = await w.call("GET", "/v1/unread", w.a2)
    entry = next(c for c in r.json()["channels"] if c["channel_id"] == mw.gen_a)
    assert entry == {"channel_id": mw.gen_a, "unread_count": 3, "mention_count": 1}
    assert r.json()["total"] == 3
    chans = (await w.call("GET", f"/v1/spaces/{w.space_a}/channels", w.a2)).json()["items"]
    assert next(c for c in chans if c["id"] == mw.gen_a)["unread_count"] == 3
    assert next(c for c in chans if c["id"] == mw.gen_a)["last_message_at"]
    # a1 sees only a2's message as unread
    r = await w.call("GET", "/v1/unread", w.a1)
    assert r.json()["total"] == 1
    # deleted messages are excluded
    await w.call("DELETE", f"/v1/messages/{m3['id']}", w.a1)
    assert (await w.call("GET", "/v1/unread", w.a2)).json()["total"] == 2
    # mark read up to m1
    r = await w.call(
        "POST", f"/v1/channels/{mw.gen_a}/read", w.a2, json={"last_read_message_id": m1["id"]}
    )
    assert r.json() == {"channel_id": mw.gen_a, "last_read_message_id": m1["id"], "unread_count": 1}
    # the marker never moves backwards
    await w.call(
        "POST", f"/v1/channels/{mw.gen_a}/read", w.a2, json={"last_read_message_id": m2["id"]}
    )
    r = await w.call(
        "POST", f"/v1/channels/{mw.gen_a}/read", w.a2, json={"last_read_message_id": m1["id"]}
    )
    assert r.json()["last_read_message_id"] == m2["id"] and r.json()["unread_count"] == 0
    # unknown or foreign message id -> 422, identical bodies
    foreign = await mw.post_ok(w.b1, mw.gen_b, "b")
    bodies = []
    for mid in (foreign["id"], str(uuid.uuid4())):
        r = await w.call(
            "POST", f"/v1/channels/{mw.gen_a}/read", w.a2, json={"last_read_message_id": mid}
        )
        assert r.status_code == 422
        bodies.append(strip_volatile(r.json()))
    assert bodies[0] == bodies[1]


# ---- pagination / polling -------------------------------------------------------------


async def test_pagination_newest_first(mw: MsgWorld) -> None:
    w = mw.w
    ids = [(await mw.post_ok(w.a2, mw.gen_a, f"m{i}"))["id"] for i in range(5)]
    seen: list[str] = []
    cursor = None
    for _ in range(5):
        qs = "?limit=2" + (f"&cursor={cursor}" if cursor else "")
        page = await _list(mw, w.a2, mw.gen_a, qs)
        seen += [m["id"] for m in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == ids[::-1]
    r = await w.call("GET", f"/v1/channels/{mw.gen_a}/messages?cursor=garbage", w.a2)
    assert r.status_code == 400
    assert (
        await w.call("GET", f"/v1/channels/{mw.gen_a}/messages?limit=101", w.a2)
    ).status_code == 422


async def test_since_polling_includes_edits_tombstones_and_replies(mw: MsgWorld) -> None:
    w = mw.w
    m1 = await mw.post_ok(w.a2, mw.gen_a, "one")
    m2 = await mw.post_ok(w.a2, mw.gen_a, "two")
    since = m2["created_at"]
    reply = await mw.post_ok(w.a1, mw.gen_a, "reply", parent_id=m1["id"])
    await w.call("PATCH", f"/v1/messages/{m1['id']}", w.a2, json={"body": "one edited"})
    await w.call("DELETE", f"/v1/messages/{m2['id']}", w.a2)
    page = await _list(mw, w.a1, mw.gen_a, "?since=" + since.replace("+", "%2B"))
    got = {m["id"]: m for m in page["items"]}
    assert set(got) == {m1["id"], m2["id"], reply["id"]}
    assert got[m1["id"]]["body"] == "one edited" and got[m2["id"]]["deleted"] is True
    stamps = [m["created_at"] for m in page["items"]]
    assert page["next_cursor"] is None and len(stamps) == 3
    # ascending by last change, paginated by cursor
    p1 = await _list(mw, w.a1, mw.gen_a, "?limit=2&since=" + since.replace("+", "%2B"))
    assert p1["next_cursor"]
    p2 = await _list(
        mw,
        w.a1,
        mw.gen_a,
        f"?limit=2&cursor={p1['next_cursor']}&since=" + since.replace("+", "%2B"),
    )
    assert [m["id"] for m in p1["items"] + p2["items"]] == [m["id"] for m in page["items"]]
