"""Shared setup for tenancy tests: two spaces, five users, a superadmin."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth.otp import FakeOtpProvider

SUPER_PHONE = "09120000001"
A1, A2, A3, B1 = "09121000001", "09121000002", "09121000003", "09122000001"


async def insert_user(db_url: str, phone: str, name: str, *, superadmin: bool = False) -> None:
    engine = create_async_engine(db_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO users (phone, name, is_superadmin) VALUES (:p, :n, :s)"),
                {"p": phone, "n": name, "s": superadmin},
            )
    finally:
        await engine.dispose()


async def login(client: httpx.AsyncClient, phone: str) -> dict[str, str]:
    r = await client.post("/v1/auth/otp/send", json={"phone": phone})
    assert r.status_code == 202, r.text
    provider = client.app.state.otp_provider  # type: ignore[attr-defined]
    assert isinstance(provider, FakeOtpProvider)
    r = await client.post(
        "/v1/auth/otp/verify", json={"phone": phone, "code": provider.codes[phone]}
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def strip_volatile(body: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k != "request_id"}


@dataclass
class World:
    client: httpx.AsyncClient
    db_url: str
    admin: dict[str, str]
    a1: dict[str, str] = field(default_factory=dict)
    a2: dict[str, str] = field(default_factory=dict)
    a3: dict[str, str] = field(default_factory=dict)
    b1: dict[str, str] = field(default_factory=dict)
    space_a: str = ""
    space_b: str = ""
    proj_a: str = ""  # visible to every member of A
    proj_a_hidden: str = ""  # only a1 is a project member
    proj_b: str = ""
    user_ids: dict[str, str] = field(default_factory=dict)  # phone -> id

    async def call(
        self, method: str, url: str, who: dict[str, str] | None, **kw: Any
    ) -> httpx.Response:
        return await self.client.request(method, url, headers=who or {}, **kw)

    async def admin_ok(self, method: str, url: str, expect: int, **kw: Any) -> Any:
        r = await self.call(method, url, self.admin, **kw)
        assert r.status_code == expect, f"{method} {url}: {r.status_code} {r.text}"
        return r.json() if r.content else None

    async def invite(
        self, space: str, phone: str, role: str, name: str, project_ids: list[str] | None = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"phone": phone, "role": role, "name": name}
        if project_ids:
            body["project_ids"] = project_ids
        out: dict[str, Any] = await self.admin_ok(
            "POST", f"/v1/admin/spaces/{space}/invitations", 201, json=body
        )
        return out


async def build_world(client: httpx.AsyncClient, db_url: str) -> World:
    await insert_user(db_url, SUPER_PHONE, "Boss", superadmin=True)
    w = World(client=client, db_url=db_url, admin=await login(client, SUPER_PHONE))
    w.space_a = (await w.admin_ok("POST", "/v1/admin/spaces", 201, json={"name": "Space A"}))["id"]
    w.space_b = (await w.admin_ok("POST", "/v1/admin/spaces", 201, json={"name": "Space B"}))["id"]
    await w.invite(w.space_a, A1, "admin", "a1")
    await w.invite(w.space_a, A2, "member", "a2")
    await w.invite(w.space_a, A3, "viewer", "a3")
    await w.invite(w.space_b, B1, "member", "b1")
    for space in (w.space_a, w.space_b):
        members = await w.admin_ok("GET", f"/v1/admin/spaces/{space}/members", 200)
        for m in members["items"]:
            w.user_ids[m["phone"]] = m["user_id"]
    w.proj_a = (
        await w.admin_ok(
            "POST",
            f"/v1/admin/spaces/{w.space_a}/projects",
            201,
            json={"name": "Open A", "plane_project_id": "plane-open"},
        )
    )["id"]
    w.proj_a_hidden = (
        await w.admin_ok(
            "POST",
            f"/v1/admin/spaces/{w.space_a}/projects",
            201,
            json={"name": "Secret A", "hidden": True, "member_ids": [w.user_ids[A1]]},
        )
    )["id"]
    w.proj_b = (
        await w.admin_ok("POST", f"/v1/admin/spaces/{w.space_b}/projects", 201, json={"name": "B1"})
    )["id"]
    w.a1, w.a2, w.a3, w.b1 = [await login(client, p) for p in (A1, A2, A3, B1)]
    return w


def random_id() -> str:
    return str(uuid.uuid4())
