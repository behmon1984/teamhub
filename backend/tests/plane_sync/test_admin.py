from __future__ import annotations

import logging
import uuid
from typing import Any

import pytest
from plane_helpers import SENTINELS
from plane_world import PlaneWorld
from sqlalchemy import select
from tenancy_helpers import A1, A2, B1

from app.models import User, UserPlaneMap

PM_ALICE = "33333333-3333-3333-3333-333333333333"
PM_BOB = "44444444-4444-4444-4444-444444444444"


def _members(pw: PlaneWorld) -> None:
    pw.plane.members = [
        {"id": PM_ALICE, "first_name": "Alice", "last_name": "A", "email": "alice@x.test",
         "display_name": "alice", "role": 15},
        {"id": PM_BOB, "first_name": "Bob", "last_name": "B", "email": "bob@x.test",
         "display_name": "bob", "role": 20},
    ]  # fmt: skip


def _urls(pw: PlaneWorld) -> list[tuple[str, str, Any]]:
    w = pw.world
    u = w.user_ids[A2]
    return [
        ("GET", f"/v1/admin/spaces/{w.space_a}/plane-link", None),
        ("POST", f"/v1/admin/spaces/{w.space_a}/plane-link", None),
        ("GET", f"/v1/admin/spaces/{w.space_a}/plane-members", None),
        ("PUT", f"/v1/admin/spaces/{w.space_a}/plane-members/{u}", {"plane_member_id": None}),
        (
            "POST",
            f"/v1/admin/users/{u}/plane-invite",
            {"space_id": w.space_a, "email": "a2@x.test"},
        ),
    ]


async def test_non_superadmin_gets_404_everywhere(linked: PlaneWorld) -> None:
    pw = linked
    for method, url, body in _urls(pw):
        for who in (pw.world.a1, pw.world.a2, pw.world.b1):  # a1 is a space admin, not superadmin
            r = await pw.world.call(method, url, who, json=body)
            assert r.status_code == 404, (method, url, r.text)
        anon = await pw.world.call(method, url, None, json=body)
        assert anon.status_code == 401


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("is_linked", [False, True])
async def test_link_status_without_public_base_url_is_409(
    make_plane_world: Any, method: str, is_linked: bool
) -> None:
    from plane_world import link

    async with make_plane_world(public_base_url=None) as pw:
        w = pw.world
        if is_linked:
            await link(pw, w.space_a)
        r = await w.admin_ok(method, f"/v1/admin/spaces/{w.space_a}/plane-link", 409)
        assert r["code"] == "conflict"
        assert r["detail"] == "TEAMHUB_PUBLIC_BASE_URL is not set"


async def test_link_status_unlinked_then_linked(pw: PlaneWorld) -> None:
    w = pw.world
    r = await w.admin_ok("GET", f"/v1/admin/spaces/{w.space_a}/plane-link", 200)
    assert r["linked"] is False and r["healthy"] is False
    assert r["workspace_slug"] is None
    # built from public_base_url (trailing slash stripped), not from the request's host
    assert r["webhook_url"] == f"https://teamhub.example.com/webhooks/plane/{w.space_a}"
    spaces = await w.admin_ok("GET", "/v1/admin/spaces", 200)
    assert {s["plane_linked"] for s in spaces["items"]} == {False}

    from plane_world import link

    await link(pw, w.space_a)
    r = await w.admin_ok("GET", f"/v1/admin/spaces/{w.space_a}/plane-link", 200)
    assert r["linked"] is True and r["workspace_slug"] == "acme"
    assert r["healthy"] is True  # freshly linked, no error
    spaces = await w.admin_ok("GET", "/v1/admin/spaces", 200)
    assert {s["id"]: s["plane_linked"] for s in spaces["items"]} == {
        w.space_a: True,
        w.space_b: False,
    }
    one = await w.admin_ok("GET", f"/v1/admin/spaces/{w.space_a}", 200)
    assert one["plane_linked"] is True
    # unknown space -> 404
    await w.admin_ok("GET", f"/v1/admin/spaces/{uuid.uuid4()}/plane-link", 404)


async def test_check_link_ok_auth_failure_and_outage(linked: PlaneWorld) -> None:
    pw, w = linked, linked.world
    url = f"/v1/admin/spaces/{w.space_a}/plane-link"
    ok = await w.admin_ok("POST", url, 200)
    assert ok["linked"] is True and ok["healthy"] is True
    # Plane rejects the key: reported as an unhealthy link, error recorded, no 5xx
    pw.plane.api_key = "rotated-elsewhere"
    bad = await w.admin_ok("POST", url, 200)
    assert bad["linked"] is True and bad["healthy"] is False
    # Plane down: 502 plane_unavailable
    pw.plane.api_key = SENTINELS[0]
    pw.plane.fail_status = 503
    r = await w.call("POST", url, w.admin)
    assert r.status_code == 502 and r.json()["code"] == "plane_unavailable"
    for s in SENTINELS:
        assert s not in r.text
    # recovery: the next successful check clears the error
    pw.plane.fail_status = None
    assert (await w.admin_ok("POST", url, 200))["healthy"] is True
    other = await w.admin_ok("POST", f"/v1/admin/spaces/{w.space_b}/plane-link", 200)
    assert other["linked"] is True


async def test_list_and_map_plane_members(linked: PlaneWorld) -> None:
    pw, w = linked, linked.world
    _members(pw)
    base = f"/v1/admin/spaces/{w.space_a}/plane-members"
    r = await w.admin_ok("GET", base, 200)
    assert {m["id"] for m in r["plane_members"]} == {PM_ALICE, PM_BOB}
    assert {m["user_id"] for m in r["mappings"]} == {w.user_ids[p] for p in (A1, A2, "09121000003")}
    assert all(m["plane_member_id"] is None for m in r["mappings"])

    a2 = w.user_ids[A2]
    m = await w.admin_ok("PUT", f"{base}/{a2}", 200, json={"plane_member_id": PM_ALICE})
    assert (m["user_id"], m["plane_member_id"], m["plane_member_email"]) == (
        a2,
        PM_ALICE,
        "alice@x.test",
    )
    r = await w.admin_ok("GET", base, 200)
    assert {x["user_id"]: x["plane_member_id"] for x in r["mappings"]}[a2] == PM_ALICE

    # same Plane member cannot map to a second user; unknown member rejected
    a1 = w.user_ids[A1]
    await w.admin_ok("PUT", f"{base}/{a1}", 400, json={"plane_member_id": PM_ALICE})
    await w.admin_ok("PUT", f"{base}/{a1}", 400, json={"plane_member_id": str(uuid.uuid4())})
    # unmap with null
    cleared = await w.admin_ok("PUT", f"{base}/{a2}", 200, json={"plane_member_id": None})
    assert cleared["plane_member_id"] is None


async def test_map_member_user_outside_space_is_404(linked: PlaneWorld) -> None:
    pw, w = linked, linked.world
    _members(pw)
    outsider = w.user_ids[B1]  # member of space B only
    r = await w.call(
        "PUT",
        f"/v1/admin/spaces/{w.space_a}/plane-members/{outsider}",
        w.admin,
        json={"plane_member_id": PM_ALICE},
    )
    assert r.status_code == 404
    r = await w.call(
        "PUT",
        f"/v1/admin/spaces/{w.space_a}/plane-members/{uuid.uuid4()}",
        w.admin,
        json={"plane_member_id": None},
    )
    assert r.status_code == 404
    async with pw.sessionmaker() as db:
        assert (await db.scalars(select(UserPlaneMap))).first() is None


async def test_invite_never_copies_another_users_sign_in_email(linked: PlaneWorld) -> None:
    pw, w = linked, linked.world
    _members(pw)
    async with pw.sessionmaker() as db:
        owner = await db.get(User, uuid.UUID(w.user_ids[A1]))
        assert owner is not None
        owner.email = "owner@x.test"
        await db.commit()
    a2 = w.user_ids[A2]
    body = {"space_id": w.space_a, "email": "Owner@x.test"}
    res = await w.admin_ok("POST", f"/v1/admin/users/{a2}/plane-invite", 200, json=body)
    assert res["status"] == "invited"
    async with pw.sessionmaker() as db:
        user = await db.get(User, uuid.UUID(a2))
        assert user is not None and user.email is None


async def test_invite_flow(linked: PlaneWorld) -> None:
    pw, w = linked, linked.world
    _members(pw)
    a2 = w.user_ids[A2]
    url = f"/v1/admin/users/{a2}/plane-invite"
    # email is required (spec: required field) -> validation error
    r = await w.call("POST", url, w.admin, json={"space_id": w.space_a})
    assert r.status_code == 422 and r.json()["code"] == "validation_error"
    r = await w.call("POST", url, w.admin, json={"space_id": w.space_a, "email": "not-an-email"})
    assert r.status_code == 422

    body = {"space_id": w.space_a, "email": "new.person@x.test"}
    first = await w.admin_ok("POST", url, 200, json=body)
    assert first["status"] == "invited" and first["plane_invitation_id"]
    # repeating returns the existing invitation instead of failing (Plane would answer 400)
    again = await w.admin_ok("POST", url, 200, json=body)
    assert again == first
    async with pw.sessionmaker() as db:
        user = await db.get(User, uuid.UUID(a2))
        assert user is not None and user.email == "new.person@x.test"  # saved to the profile
        row = await db.get(UserPlaneMap, (uuid.UUID(w.space_a), uuid.UUID(a2)))
        assert row is not None and row.plane_member_id is None and row.invited_at is not None

    # someone who is already a Plane member is mapped immediately
    a1 = w.user_ids[A1]
    res = await w.admin_ok(
        "POST",
        f"/v1/admin/users/{a1}/plane-invite",
        200,
        json={"space_id": w.space_a, "email": "ALICE@x.test"},
    )
    assert res["status"] == "already_member"
    res = await w.admin_ok(
        "POST",
        f"/v1/admin/users/{a1}/plane-invite",
        200,
        json={"space_id": w.space_a, "email": "alice@x.test"},
    )
    assert res["status"] == "mapped"
    # the same email cannot be claimed for a second user of the space
    a3 = w.user_ids["09121000003"]
    r = await w.call(
        "POST",
        f"/v1/admin/users/{a3}/plane-invite",
        w.admin,
        json={"space_id": w.space_a, "email": "alice@x.test"},
    )
    assert r.status_code == 409


async def test_invite_unknown_or_outside_user_404_and_plane_down_502(linked: PlaneWorld) -> None:
    pw, w = linked, linked.world
    outsider = w.user_ids[B1]
    body = {"space_id": w.space_a, "email": "o@x.test"}
    assert (
        await w.call("POST", f"/v1/admin/users/{outsider}/plane-invite", w.admin, json=body)
    ).status_code == 404
    assert (
        await w.call("POST", f"/v1/admin/users/{uuid.uuid4()}/plane-invite", w.admin, json=body)
    ).status_code == 404
    pw.plane.fail_status = 500
    r = await w.call("POST", f"/v1/admin/users/{w.user_ids[A2]}/plane-invite", w.admin, json=body)
    assert r.status_code == 502 and r.json()["code"] == "plane_unavailable"
    async with pw.sessionmaker() as db:
        assert (await db.scalars(select(UserPlaneMap))).first() is None  # nothing half-done


async def test_unlinked_space_member_endpoints_404(pw: PlaneWorld) -> None:
    w = pw.world
    base = f"/v1/admin/spaces/{w.space_a}/plane-members"
    await w.admin_ok("GET", base, 404)
    await w.admin_ok("PUT", f"{base}/{w.user_ids[A2]}", 404, json={"plane_member_id": None})
    await w.admin_ok(
        "POST",
        f"/v1/admin/users/{w.user_ids[A2]}/plane-invite",
        404,
        json={"space_id": w.space_a, "email": "q@x.test"},
    )


async def test_no_secret_in_any_response_or_log(
    linked: PlaneWorld, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    pw, w = linked, linked.world
    _members(pw)
    texts: list[str] = []
    for method, url, body in _urls(pw):
        r = await w.call(method, url, w.admin, json=body)
        texts.append(r.text)
    texts.append((await w.call("GET", f"/v1/admin/spaces/{w.space_a}/plane-members", w.admin)).text)
    pw.plane.fail_status = 500
    texts.append((await w.call("POST", _urls(pw)[1][1], w.admin)).text)
    blob = "\n".join(texts) + caplog.text + repr(pw.env)
    for s in SENTINELS:
        assert s not in blob
