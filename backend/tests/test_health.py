from collections.abc import AsyncIterator

import httpx
import pytest

from app.config import Settings
from app.main import create_app


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    # Port 1 on localhost: nothing listens, so the DB is unreachable.
    settings = Settings(
        env="development",
        database_url="postgresql+asyncpg://u:pw@127.0.0.1:1/db",  # type: ignore[arg-type]
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


async def test_healthz(client: httpx.AsyncClient) -> None:
    r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


async def test_readyz_503_when_db_down(client: httpx.AsyncClient) -> None:
    r = await client.get("/readyz")
    assert r.status_code == 503
    assert "pw" not in r.text


async def test_request_id_echoed(client: httpx.AsyncClient) -> None:
    r = await client.get("/healthz", headers={"X-Request-ID": "abc-123"})
    assert r.headers["x-request-id"] == "abc-123"
    r2 = await client.get("/healthz")
    assert len(r2.headers["x-request-id"]) >= 16


async def test_docs_enabled_in_development(client: httpx.AsyncClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert (await client.get(path)).status_code == 200


async def test_docs_disabled_in_production(tmp_path: object) -> None:
    from pathlib import Path

    d = Path(str(tmp_path))
    files = {}
    for name in ("database_url", "jwt_signing_key", "master_key"):
        p = d / name
        p.write_text("x-" + name)
        files[f"{name}_file"] = str(p)
    mail = {"email_from": "TeamHub <noreply@example.com>", "resend_api_key": "re_test"}
    app = create_app(Settings(env="production", **files, **mail))  # type: ignore[arg-type]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert (await c.get(path)).status_code == 404
        assert (await c.get("/healthz")).status_code == 200
