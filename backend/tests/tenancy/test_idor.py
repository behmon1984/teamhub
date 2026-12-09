"""Cross-space isolation: every space/project endpoint, every admin route."""

from __future__ import annotations

import pytest
from tenancy_helpers import World, random_id, strip_volatile

SPACE_ENDPOINTS = [
    "/v1/spaces/{space}",
    "/v1/spaces/{space}/members",
    "/v1/spaces/{space}/projects",
]
PROJECT_ENDPOINTS = ["/v1/projects/{project}", "/v1/projects/{project}/members"]


@pytest.mark.parametrize("template", SPACE_ENDPOINTS)
async def test_cross_space_idor_space_endpoints(world: World, template: str) -> None:
    real = await world.call("GET", template.format(space=world.space_a), world.b1)
    fake = await world.call("GET", template.format(space=random_id()), world.b1)
    assert real.status_code == fake.status_code == 404
    assert real.json()["code"] == "not_found"
    assert strip_volatile(real.json()) == strip_volatile(fake.json())
    # ... while the legitimate member of the same space gets through.
    assert (
        await world.call("GET", template.format(space=world.space_a), world.a2)
    ).status_code == 200


@pytest.mark.parametrize("template", PROJECT_ENDPOINTS)
async def test_cross_space_idor_project_endpoints(world: World, template: str) -> None:
    for project in (world.proj_a, world.proj_a_hidden):
        real = await world.call("GET", template.format(project=project), world.b1)
        fake = await world.call("GET", template.format(project=random_id()), world.b1)
        assert real.status_code == fake.status_code == 404
        assert strip_volatile(real.json()) == strip_volatile(fake.json())
    assert (
        await world.call("GET", template.format(project=world.proj_a), world.a2)
    ).status_code == 200


async def test_b1_listings_never_mention_space_a(world: World) -> None:
    spaces = (await world.call("GET", "/v1/spaces", world.b1)).json()
    assert [s["id"] for s in spaces["items"]] == [world.space_b]
    for url in (f"/v1/spaces/{world.space_b}/members", f"/v1/spaces/{world.space_b}/projects"):
        text = (await world.call("GET", url, world.b1)).text
        assert world.space_a not in text and world.proj_a not in text
        assert "Space A" not in text and "09121" not in text


async def test_hidden_project_invisible_to_non_project_members(world: World) -> None:
    listing = (await world.call("GET", f"/v1/spaces/{world.space_a}/projects", world.a2)).json()
    assert [p["id"] for p in listing["items"]] == [world.proj_a]
    for url in (
        f"/v1/projects/{world.proj_a_hidden}",
        f"/v1/projects/{world.proj_a_hidden}/members",
    ):
        r = await world.call("GET", url, world.a2)
        assert r.status_code == 404
        assert r.json()["code"] == "not_found"
    # the viewer is not on it either
    assert (
        await world.call("GET", f"/v1/projects/{world.proj_a_hidden}", world.a3)
    ).status_code == 404
    # a1 (explicit project member) and the superadmin do see it
    listing = (await world.call("GET", f"/v1/spaces/{world.space_a}/projects", world.a1)).json()
    assert {p["id"] for p in listing["items"]} == {world.proj_a, world.proj_a_hidden}
    for who in (world.a1, world.admin):
        r = await world.call("GET", f"/v1/projects/{world.proj_a_hidden}", who)
        assert r.status_code == 200 and r.json()["hidden"] is True
    members = (
        await world.call("GET", f"/v1/projects/{world.proj_a_hidden}/members", world.a1)
    ).json()
    assert [m["name"] for m in members["items"]] == ["a1"]


def _admin_routes(w: World) -> list[tuple[str, str, dict[str, object] | None]]:
    s, p, u, i = w.space_a, w.proj_a, random_id(), random_id()
    base = f"/v1/admin/spaces/{s}"
    return [
        ("GET", "/v1/admin/spaces", None),
        ("POST", "/v1/admin/spaces", {"name": "x"}),
        ("GET", base, None),
        ("PATCH", base, {"name": "x"}),
        ("DELETE", base, None),
        ("GET", f"{base}/projects", None),
        ("POST", f"{base}/projects", {"name": "x"}),
        ("GET", f"/v1/admin/projects/{p}", None),
        ("PATCH", f"/v1/admin/projects/{p}", {"name": "x"}),
        ("DELETE", f"/v1/admin/projects/{p}", None),
        ("GET", f"{base}/invitations", None),
        ("POST", f"{base}/invitations", {"phone": "09125550000", "role": "member"}),
        ("DELETE", f"/v1/admin/invitations/{i}", None),
        ("GET", f"{base}/members", None),
        ("PATCH", f"{base}/members/{u}", {"role": "admin"}),
        ("DELETE", f"{base}/members/{u}", None),
    ]


async def test_every_admin_route_is_404_for_non_superadmin(world: World) -> None:
    unknown = await world.call("GET", f"/v1/{random_id()}/nothing", world.a1)
    assert unknown.status_code == 404
    for who in (world.a1, world.a2, world.a3, world.b1):  # a1 is even a space admin
        for method, url, body in _admin_routes(world):
            r = (
                await world.call(method, url, who, json=body)
                if body
                else await world.call(method, url, who)
            )
            assert r.status_code == 404, f"{method} {url} -> {r.status_code}"
            assert strip_volatile(r.json()) == strip_volatile(unknown.json()), f"{method} {url}"
    # nothing was changed by those calls
    assert (await world.call("GET", f"/v1/spaces/{world.space_a}", world.a2)).status_code == 200


async def test_admin_routes_require_authentication(world: World) -> None:
    for method, url, _ in _admin_routes(world):
        assert (await world.call(method, url, None)).status_code == 401


async def test_deleted_space_and_project_are_404_for_members(world: World) -> None:
    await world.admin_ok("DELETE", f"/v1/admin/projects/{world.proj_a}", 204)
    assert (await world.call("GET", f"/v1/projects/{world.proj_a}", world.a2)).status_code == 404
    assert (await world.call("GET", f"/v1/projects/{world.proj_a}", world.admin)).status_code == 404
    await world.admin_ok("DELETE", f"/v1/admin/projects/{world.proj_a_hidden}", 204)
    await world.admin_ok("DELETE", f"/v1/admin/spaces/{world.space_a}", 204)
    for url in (f"/v1/spaces/{world.space_a}", f"/v1/spaces/{world.space_a}/projects"):
        assert (await world.call("GET", url, world.a1)).status_code == 404
        assert (await world.call("GET", url, world.admin)).status_code == 404
    spaces = (await world.call("GET", "/v1/spaces", world.a1)).json()
    assert spaces["items"] == []
