from collections.abc import AsyncIterator

import httpx
import pytest

from app.config import Settings
from app.main import create_app

ORIGIN = "https://chat.example.com"
DB = "postgresql+asyncpg://u:pw@127.0.0.1:1/db"
ZERO = "00000000-0000-0000-0000-000000000000"


def _client(origins: list[str]) -> httpx.AsyncClient:
    app = create_app(
        Settings(env="development", database_url=DB, cors_allow_origins=origins)  # type: ignore[arg-type]
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def cors() -> AsyncIterator[httpx.AsyncClient]:
    async with _client([ORIGIN]) as c:
        yield c


@pytest.fixture
async def no_cors() -> AsyncIterator[httpx.AsyncClient]:
    async with _client([]) as c:
        yield c


PREFLIGHT = {
    "Access-Control-Request-Method": "POST",
    "Access-Control-Request-Headers": "authorization, content-type",
}


async def test_preflight_allowed_origin(cors: httpx.AsyncClient) -> None:
    r = await cors.options(f"/v1/media/{ZERO}", headers={"Origin": ORIGIN, **PREFLIGHT})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == ORIGIN
    assert "access-control-allow-credentials" not in r.headers
    assert r.headers["access-control-max-age"] == "600"
    methods = {m.strip() for m in r.headers["access-control-allow-methods"].split(",")}
    assert methods == {"GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"}
    allowed = r.headers["access-control-allow-headers"].lower()
    assert "authorization" in allowed
    assert "content-type" in allowed


async def test_disallowed_origin_gets_no_header(cors: httpx.AsyncClient) -> None:
    r = await cors.options("/healthz", headers={"Origin": "https://evil.example", **PREFLIGHT})
    assert "access-control-allow-origin" not in r.headers
    r = await cors.get("/healthz", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers


async def test_default_has_no_cors(no_cors: httpx.AsyncClient) -> None:
    r = await no_cors.options("/healthz", headers={"Origin": ORIGIN, **PREFLIGHT})
    assert not [h for h in r.headers if h.startswith("access-control-")]
    r = await no_cors.get("/healthz", headers={"Origin": ORIGIN})
    assert not [h for h in r.headers if h.startswith("access-control-")]


async def test_simple_get_has_cors_and_exposes_headers(cors: httpx.AsyncClient) -> None:
    r = await cors.get("/healthz", headers={"Origin": ORIGIN})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == ORIGIN
    assert r.headers["access-control-expose-headers"] == "Retry-After, X-Request-Id"


async def test_media_and_attachment_routes_get_cors(cors: httpx.AsyncClient) -> None:
    # Error responses (bad signature / no token) still carry the header for an allowed origin.
    media = await cors.get(
        f"/v1/media/{ZERO}", params={"exp": 1, "sig": "x"}, headers={"Origin": ORIGIN}
    )
    assert media.status_code in (404, 503)  # DB is unreachable in this fixture
    assert media.headers["access-control-allow-origin"] == ORIGIN
    att = await cors.get(f"/v1/attachments/{ZERO}", headers={"Origin": ORIGIN})
    assert att.status_code in (401, 403, 503)
    assert att.headers["access-control-allow-origin"] == ORIGIN


def test_origins_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEAMHUB_CORS_ALLOW_ORIGINS", "https://a.example, https://b.example/")
    assert Settings().cors_allow_origins == ["https://a.example", "https://b.example"]
    monkeypatch.setenv("TEAMHUB_CORS_ALLOW_ORIGINS", '["https://c.example"]')
    assert Settings().cors_allow_origins == ["https://c.example"]
    monkeypatch.setenv("TEAMHUB_CORS_ALLOW_ORIGINS", "")
    assert Settings().cors_allow_origins == []
