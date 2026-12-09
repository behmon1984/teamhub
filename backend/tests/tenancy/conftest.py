from __future__ import annotations

import httpx
import pytest
from tenancy_helpers import World, build_world


@pytest.fixture
async def world(app_client: httpx.AsyncClient, db_url: str) -> World:
    return await build_world(app_client, db_url)
