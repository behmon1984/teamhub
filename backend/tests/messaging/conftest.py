from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

# Reuse the tenancy world (two spaces, five users) without turning tests into a package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tenancy"))

from msg_helpers import MsgWorld  # noqa: E402
from tenancy_helpers import World, build_world  # noqa: E402


async def _channels(w: World, who: dict[str, str], space: str) -> list[dict[str, Any]]:
    r = await w.call("GET", f"/v1/spaces/{space}/channels", who)
    assert r.status_code == 200, r.text
    items: list[dict[str, Any]] = r.json()["items"]
    return items


@pytest.fixture
async def world(app_client: httpx.AsyncClient, db_url: str) -> World:
    return await build_world(app_client, db_url)


@pytest.fixture
async def mw(world: World) -> MsgWorld:
    a = await _channels(world, world.a1, world.space_a)
    b = await _channels(world, world.b1, world.space_b)

    def by(items: list[dict[str, Any]], **kw: Any) -> str:
        return next(i["id"] for i in items if all(i.get(k) == v for k, v in kw.items()))

    return MsgWorld(
        w=world,
        gen_a=by(a, kind="general"),
        proj_a_ch=by(a, project_id=world.proj_a),
        hidden_ch=by(a, project_id=world.proj_a_hidden),
        gen_b=by(b, kind="general"),
        proj_b_ch=by(b, project_id=world.proj_b),
    )
