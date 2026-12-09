"""The request body cap is global: oversize is rejected before any route (or auth) runs."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest
from media_helpers import png_bytes, sql, upload
from tenancy_helpers import World

from app.config import Settings

LIMIT = 10_000
CAP = 100_000


@pytest.fixture
def make_settings(make_settings: Callable[..., Settings]) -> Callable[..., Settings]:
    def _make(**overrides: object) -> Settings:
        return make_settings(max_body_bytes=LIMIT, media_max_bytes=CAP, **overrides)

    return _make


def _json(size: int) -> bytes:
    return json.dumps({"phone": "+989121234567", "pad": "x" * size}).encode()


async def test_oversize_json_is_413_without_reaching_the_route(
    app_client: httpx.AsyncClient, db_url: str
) -> None:
    r = await app_client.post(
        "/v1/auth/otp/send", content=_json(LIMIT), headers={"Content-Type": "application/json"}
    )
    assert r.status_code == 413
    assert r.json()["code"] == "payload_too_large"
    # The route never ran: it would have recorded a rate-limit event.
    assert await sql(db_url, "SELECT 1 FROM rate_events") == []


async def test_chunked_oversize_is_413(app_client: httpx.AsyncClient, db_url: str) -> None:
    body = _json(LIMIT)

    async def chunks() -> AsyncIterator[bytes]:
        for i in range(0, len(body), 1000):
            yield body[i : i + 1000]

    r = await app_client.post(
        "/v1/auth/otp/send", content=chunks(), headers={"Content-Type": "application/json"}
    )
    assert r.status_code == 413
    assert r.json()["code"] == "payload_too_large"
    assert await sql(db_url, "SELECT 1 FROM rate_events") == []


async def test_normal_requests_are_unaffected(app_client: httpx.AsyncClient) -> None:
    r = await app_client.post("/v1/auth/otp/send", json={"phone": "+989121234567"})
    assert r.status_code != 413
    assert (await app_client.get("/healthz")).status_code == 200


async def test_get_is_not_capped(app_client: httpx.AsyncClient) -> None:
    r = await app_client.request("GET", "/healthz", content=b"x" * (LIMIT + 1))
    assert r.status_code == 200


async def test_uploads_keep_their_own_larger_limit(world: World, media_dir: Path) -> None:
    data = png_bytes() + b"\x00" * (LIMIT * 3)  # far over the JSON cap, under the file cap
    assert len(data) < CAP
    r = await upload(world.client, world.a2, data, space_id=world.space_a)
    assert r.status_code == 201, r.text
    too_big = png_bytes() + b"\x00" * (CAP + 300_000)  # over file cap + framing allowance
    r = await upload(world.client, world.a2, too_big, space_id=world.space_a)
    assert r.status_code == 413
