from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from plane_helpers import MASTER_KEY, FakePlane, no_sleep
from plane_world import SECRET_B, PlaneWorld, link
from tenancy_helpers import build_world

from app.config import Settings
from app.main import create_app
from app.plane_sync.service import PlaneEnv


@pytest.fixture
def plane() -> FakePlane:
    return FakePlane()


@pytest.fixture
def plane_settings(make_settings):  # type: ignore[no-untyped-def]
    def _make(**overrides: object) -> Settings:
        values: dict[str, object] = {
            "master_key": MASTER_KEY,
            "plane_requests_per_minute": 600,
            "plane_base_url": "https://plane.test",
            "public_base_url": "https://teamhub.example.com/",
        }
        values.update(overrides)
        return make_settings(**values)  # type: ignore[no-any-return]

    return _make


@pytest.fixture
def make_plane_world(plane: FakePlane, plane_settings, db_url: str):  # type: ignore[no-untyped-def]
    """Factory (so a test can override settings): returns an async context manager."""

    @contextlib.asynccontextmanager
    async def _make(**overrides: object) -> AsyncIterator[PlaneWorld]:
        settings = plane_settings(**overrides)
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            env = PlaneEnv(settings, transport=plane.transport(), sleep=no_sleep)
            app.state.plane_env = env
            transport = httpx.ASGITransport(app=app, client=("203.0.113.9", 5000))
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
                c.app = app  # type: ignore[attr-defined]
                world = await build_world(c, db_url)
                project = str(uuid.uuid4())
                plane.add_project(project)
                await world.admin_ok(
                    "PATCH",
                    f"/v1/admin/projects/{world.proj_a}",
                    200,
                    json={"plane_project_id": project},
                )
                yield PlaneWorld(
                    world, plane, env, settings, app.state.sessionmaker, plane_project_a=project
                )

    return _make


@pytest.fixture
async def pw(make_plane_world) -> AsyncIterator[PlaneWorld]:  # type: ignore[no-untyped-def]
    async with make_plane_world() as w:
        yield w


@pytest.fixture
async def linked(pw: PlaneWorld) -> PlaneWorld:
    """Space A linked to the fake Plane (secret SECRET); space B linked with another secret."""
    await link(pw, pw.world.space_a)
    await link(pw, pw.world.space_b, SECRET_B)
    pw.plane.requests.clear()  # link validation calls are not part of the test under way
    return pw
