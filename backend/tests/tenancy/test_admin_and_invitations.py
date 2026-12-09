"""Admin CRUD, invitations, role/membership rules and the scoped access helpers."""

from __future__ import annotations

import uuid

import asyncpg  # type: ignore[import-untyped]
import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from tenancy_helpers import A1, A2, A3, B1, World, login, random_id

from app.api.errors import ApiError
from app.models import SpaceRole, User
from app.tenancy import get_project_for, get_space_for


async def test_admin_space_crud(world: World) -> None:
    created = await world.admin_ok("POST", "/v1/admin/spaces", 201, json={"name": "Fresh"})
    assert created["name"] == "Fresh" and created["member_count"] == 0
    sid = created["id"]
    listing = await world.admin_ok("GET", "/v1/admin/spaces", 200)
    assert {s["id"] for s in listing["items"]} >= {sid, world.space_a, world.space_b}
    one = await world.admin_ok("GET", f"/v1/admin/spaces/{world.space_a}", 200)
    assert one["member_count"] == 3 and one["project_count"] == 2 and one["plane_linked"] is False
    upd = await world.admin_ok("PATCH", f"/v1/admin/spaces/{sid}", 200, json={"name": "Renamed"})
    assert upd["name"] == "Renamed"
    # a space with live projects cannot be deleted
    r = await world.call("DELETE", f"/v1/admin/spaces/{world.space_a}", world.admin)
    assert r.status_code == 409 and r.json()["code"] == "conflict"
    await world.admin_ok("DELETE", f"/v1/admin/spaces/{sid}", 204)
    assert (await world.call("GET", f"/v1/admin/spaces/{sid}", world.admin)).status_code == 404
    bad = await world.call("POST", "/v1/admin/spaces", world.admin, json={"name": ""})
    assert bad.status_code == 422 and bad.json()["code"] == "validation_error"


async def test_pagination(world: World) -> None:
    first = await world.admin_ok("GET", "/v1/admin/spaces?limit=1", 200)
    assert len(first["items"]) == 1 and first["next_cursor"]
    second = await world.admin_ok(
        "GET", f"/v1/admin/spaces?limit=1&cursor={first['next_cursor']}", 200
    )
    assert second["items"][0]["id"] != first["items"][0]["id"] and second["next_cursor"] is None
    r = await world.call("GET", "/v1/admin/spaces?cursor=%25%25", world.admin)
    assert r.status_code == 400


async def test_admin_project_crud_and_plane_id_visibility(world: World) -> None:
    sa = world.space_a
    p = await world.admin_ok(
        "POST",
        f"/v1/admin/spaces/{sa}/projects",
        201,
        json={"name": "پروژه", "description": "d", "plane_project_id": "pl-1"},
    )
    assert p["plane_project_id"] == "pl-1" and p["hidden"] is False and p["space_id"] == sa
    got = await world.admin_ok("GET", f"/v1/admin/projects/{p['id']}", 200)
    assert got["name"] == "پروژه"
    upd = await world.admin_ok(
        "PATCH",
        f"/v1/admin/projects/{p['id']}",
        200,
        json={"name": "N", "hidden": True, "plane_project_id": None, "member_ids": []},
    )
    assert upd["name"] == "N" and upd["hidden"] is True and "plane_project_id" not in upd
    listing = await world.admin_ok("GET", f"/v1/admin/spaces/{sa}/projects", 200)
    assert p["id"] in {x["id"] for x in listing["items"]}
    await world.admin_ok("DELETE", f"/v1/admin/projects/{p['id']}", 204)
    assert (
        await world.call("GET", f"/v1/admin/projects/{p['id']}", world.admin)
    ).status_code == 404
    # plane_project_id: shown to the superadmin, never to members
    r = await world.call("GET", f"/v1/projects/{world.proj_a}", world.admin)
    assert r.json()["plane_project_id"] == "plane-open"
    r = await world.call("GET", f"/v1/projects/{world.proj_a}", world.a2)
    assert "plane_project_id" not in r.json()
    listing = (await world.call("GET", f"/v1/spaces/{sa}/projects", world.a2)).json()
    assert all("plane_project_id" not in x for x in listing["items"])


async def test_project_members_must_be_space_members(world: World) -> None:
    b1_id = world.user_ids[B1]
    r = await world.call(
        "POST",
        f"/v1/admin/spaces/{world.space_a}/projects",
        world.admin,
        json={"name": "x", "member_ids": [b1_id]},
    )
    assert r.status_code == 422 and r.json()["code"] == "validation_error"
    r = await world.call(
        "PATCH",
        f"/v1/admin/projects/{world.proj_a_hidden}",
        world.admin,
        json={"member_ids": [world.user_ids[A2], b1_id]},
    )
    assert r.status_code == 422
    # unchanged after the failed update
    members = (
        await world.call("GET", f"/v1/projects/{world.proj_a_hidden}/members", world.a1)
    ).json()
    assert [m["name"] for m in members["items"]] == ["a1"]
    # invitation project_ids must be projects of the invited space
    r = await world.call(
        "POST",
        f"/v1/admin/spaces/{world.space_a}/invitations",
        world.admin,
        json={"phone": "09125550001", "role": "member", "project_ids": [world.proj_b]},
    )
    assert r.status_code == 422
    # valid update
    await world.admin_ok(
        "PATCH",
        f"/v1/admin/projects/{world.proj_a_hidden}",
        200,
        json={"member_ids": [world.user_ids[A2], world.user_ids[A3]]},
    )
    assert (
        await world.call("GET", f"/v1/projects/{world.proj_a_hidden}", world.a2)
    ).status_code == 200
    assert (
        await world.call("GET", f"/v1/projects/{world.proj_a_hidden}", world.a1)
    ).status_code == 404


async def test_removing_space_member_drops_project_membership(world: World) -> None:
    await world.admin_ok(
        "DELETE", f"/v1/admin/spaces/{world.space_a}/members/{world.user_ids[A1]}", 204
    )
    assert (await world.call("GET", f"/v1/spaces/{world.space_a}", world.a1)).status_code == 404
    members = (
        await world.call("GET", f"/v1/projects/{world.proj_a_hidden}/members", world.admin)
    ).json()
    assert members["items"] == []
    r = await world.call(
        "DELETE", f"/v1/admin/spaces/{world.space_a}/members/{world.user_ids[A1]}", world.admin
    )
    assert r.status_code == 404  # already gone


async def test_member_listing_and_role_change(world: World) -> None:
    listing = await world.admin_ok("GET", f"/v1/admin/spaces/{world.space_a}/members", 200)
    roles = {m["name"]: m["role"] for m in listing["items"]}
    assert roles == {"a1": "admin", "a2": "member", "a3": "viewer"}
    assert all("phone" in m for m in listing["items"])
    changed = await world.admin_ok(
        "PATCH",
        f"/v1/admin/spaces/{world.space_a}/members/{world.user_ids[A3]}",
        200,
        json={"role": "member"},
    )
    assert changed["role"] == "member"
    assert (await world.call("GET", f"/v1/spaces/{world.space_a}", world.a3)).json()[
        "my_role"
    ] == "member"
    r = await world.call(
        "PATCH",
        f"/v1/admin/spaces/{world.space_a}/members/{world.user_ids[B1]}",  # member of B only
        world.admin,
        json={"role": "admin"},
    )
    assert r.status_code == 404
    # phone numbers are only shown to space admins and the superadmin
    as_admin = (await world.call("GET", f"/v1/spaces/{world.space_a}/members", world.a1)).json()
    as_member = (await world.call("GET", f"/v1/spaces/{world.space_a}/members", world.a2)).json()
    assert all("phone" in m for m in as_admin["items"])
    assert all("phone" not in m for m in as_member["items"])
    assert (await world.call("GET", f"/v1/spaces/{world.space_a}", world.a2)).json()[
        "my_role"
    ] == "member"


async def test_invite_new_phone_can_login_and_sees_only_that_space(world: World) -> None:
    phone = "09127770001"
    inv = await world.invite(world.space_b, phone, "viewer", "Newbie", [world.proj_b])
    assert inv["status"] == "pending" and inv["project_ids"] == [world.proj_b]
    listing = await world.admin_ok("GET", f"/v1/admin/spaces/{world.space_b}/invitations", 200)
    assert [i["status"] for i in listing["items"] if i["phone"] == phone] == ["pending"]
    # duplicate invite for an existing member is a conflict
    r = await world.call(
        "POST",
        f"/v1/admin/spaces/{world.space_b}/invitations",
        world.admin,
        json={"phone": phone, "role": "member"},
    )
    assert r.status_code == 409 and r.json()["code"] == "conflict"

    who = await login(world.client, phone)
    me = (await world.call("GET", "/v1/me", who)).json()
    assert me["name"] == "Newbie" and me["is_superadmin"] is False
    spaces = (await world.call("GET", "/v1/spaces", who)).json()["items"]
    assert [(s["id"], s["my_role"]) for s in spaces] == [(world.space_b, "viewer")]
    assert (await world.call("GET", f"/v1/spaces/{world.space_a}", who)).status_code == 404
    assert (await world.call("GET", f"/v1/projects/{world.proj_a}", who)).status_code == 404
    assert (await world.call("GET", f"/v1/projects/{world.proj_b}", who)).status_code == 200
    # first OTP verify marked it accepted; accepted invitations cannot be revoked
    listing = await world.admin_ok("GET", f"/v1/admin/spaces/{world.space_b}/invitations", 200)
    assert [i["status"] for i in listing["items"] if i["phone"] == phone] == ["accepted"]
    r = await world.call("DELETE", f"/v1/admin/invitations/{inv['id']}", world.admin)
    assert r.status_code == 409


async def test_revoke_before_accept_removes_access_but_not_user(world: World) -> None:
    phone = "09127770002"
    inv = await world.invite(world.space_b, phone, "member", "Ghost", [world.proj_b])
    await world.admin_ok("DELETE", f"/v1/admin/invitations/{inv['id']}", 204)
    await world.admin_ok("DELETE", f"/v1/admin/invitations/{inv['id']}", 204)  # idempotent
    listing = await world.admin_ok("GET", f"/v1/admin/spaces/{world.space_b}/invitations", 200)
    assert [i["status"] for i in listing["items"] if i["phone"] == phone] == ["revoked"]
    members = await world.admin_ok("GET", f"/v1/admin/spaces/{world.space_b}/members", 200)
    assert phone not in {m["phone"] for m in members["items"]}
    # the user row survives, can still log in, and sees nothing
    conn = await asyncpg.connect(world.db_url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        assert await conn.fetchval("SELECT count(*) FROM users WHERE phone = $1", phone) == 1
        assert await conn.fetchval("SELECT count(*) FROM project_members") == 1  # only a1's
    finally:
        await conn.close()
    who = await login(world.client, phone)
    assert (await world.call("GET", "/v1/spaces", who)).json()["items"] == []
    assert (await world.call("GET", f"/v1/spaces/{world.space_b}", who)).status_code == 404
    r = await world.call("DELETE", f"/v1/admin/invitations/{random_id()}", world.admin)
    assert r.status_code == 404


async def test_invite_existing_logged_in_user_is_accepted_immediately(world: World) -> None:
    inv = await world.invite(world.space_b, A2, "viewer", "ignored")
    assert inv["status"] == "accepted"
    spaces = (await world.call("GET", "/v1/spaces", world.a2)).json()["items"]
    assert {s["id"] for s in spaces} == {world.space_a, world.space_b}


async def test_invitation_validation(world: World) -> None:
    r = await world.call(
        "POST",
        f"/v1/admin/spaces/{world.space_a}/invitations",
        world.admin,
        json={"phone": "123", "role": "member"},
    )
    assert r.status_code == 422
    r = await world.call(
        "POST",
        f"/v1/admin/spaces/{random_id()}/invitations",
        world.admin,
        json={"phone": "09125550002", "role": "member"},
    )
    assert r.status_code == 404


# ---- scoped access helpers (also covers the viewer 403 forbidden_role path) -------------


async def _user(sm: async_sessionmaker, phone: str) -> User:  # type: ignore[type-arg]
    async with sm() as s:
        from sqlalchemy import select

        u = await s.scalar(select(User).where(User.phone == phone))
        assert u is not None
        return u


async def test_scoped_helpers_roles(world: World) -> None:
    engine = create_async_engine(world.db_url)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    try:
        a3 = await _user(sm, A3)
        a2 = await _user(sm, A2)
        b1 = await _user(sm, B1)
        boss = await _user(sm, "09120000001")
        sa, pa, ph = (uuid.UUID(x) for x in (world.space_a, world.proj_a, world.proj_a_hidden))
        async with sm() as db:
            # viewer: may read, but is Forbidden above viewer
            assert (await get_space_for(db, a3, sa)).id == sa
            assert (await get_space_for(db, a3, sa, SpaceRole.viewer)).id == sa
            with pytest.raises(ApiError) as exc:
                await get_space_for(db, a3, sa, SpaceRole.member)
            assert (exc.value.status, exc.value.code) == (403, "forbidden_role")
            with pytest.raises(ApiError) as exc:
                await get_project_for(db, a3, pa, SpaceRole.member)
            assert (exc.value.status, exc.value.code) == (403, "forbidden_role")
            # member passes member, fails admin
            assert (await get_project_for(db, a2, pa, SpaceRole.member)).id == pa
            with pytest.raises(ApiError) as exc:
                await get_space_for(db, a2, sa, SpaceRole.admin)
            assert exc.value.status == 403
            # non-members get 404 even when asking for the lowest role; hidden project too
            for call in (
                get_space_for(db, b1, sa, SpaceRole.viewer),
                get_project_for(db, b1, pa),
                get_project_for(db, a2, ph),
                get_space_for(db, a2, uuid.uuid4()),
            ):
                with pytest.raises(ApiError) as exc:
                    await call
                assert (exc.value.status, exc.value.code) == (404, "not_found")
            # superadmin passes every role check and sees hidden projects
            assert (await get_space_for(db, boss, sa, SpaceRole.admin)).id == sa
            assert (await get_project_for(db, boss, ph, SpaceRole.admin)).id == ph
    finally:
        await engine.dispose()


async def test_non_superadmin_admin_body_matches_unknown_route(
    app_client: httpx.AsyncClient, world: World
) -> None:
    r = await app_client.get("/v1/admin/spaces", headers=world.a1)
    unknown = await app_client.get("/v1/does/not/exist", headers=world.a1)
    assert r.status_code == 404
    assert {k: v for k, v in r.json().items() if k != "request_id"} == {
        k: v for k, v in unknown.json().items() if k != "request_id"
    }
