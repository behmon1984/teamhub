"""Test world for Plane sync: the tenancy world + a fake Plane + injected PlaneEnv."""

from __future__ import annotations

import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from plane_helpers import SECRET, SLUG, FakePlane, sign
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tenancy"))
from tenancy_helpers import World  # noqa: E402

from app.config import Settings  # noqa: E402
from app.models import Space  # noqa: E402
from app.plane_sync.link import link_space  # noqa: E402
from app.plane_sync.service import PlaneEnv  # noqa: E402

SECRET_B = "whsec_OTHER_SPACE_SECRET_789"


@dataclass
class PlaneWorld:
    world: World
    plane: FakePlane
    env: PlaneEnv
    settings: Settings
    sessionmaker: async_sessionmaker[AsyncSession]
    plane_project_a: str  # Plane project id mapped to TeamHub project `proj_a`

    @property
    def client(self) -> httpx.AsyncClient:
        return self.world.client

    async def post_webhook(
        self, space_id: str, payload: dict[str, Any], secret: str = SECRET
    ) -> httpx.Response:
        body, headers = sign(secret, payload)
        return await self.client.post(f"/webhooks/plane/{space_id}", content=body, headers=headers)


async def link(pw: PlaneWorld, space_id: str, secret: str = SECRET) -> None:
    async with pw.sessionmaker() as db:
        space = await db.get(Space, uuid.UUID(space_id))
        assert space is not None
        await link_space(db, pw.env, space, SLUG, pw.plane.api_key, secret)
