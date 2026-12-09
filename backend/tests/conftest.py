import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import asyncpg  # type: ignore[import-untyped]
import httpx
import pytest
from alembic import command
from alembic.config import Config

from app.config import Settings, get_settings
from app.main import create_app

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _find_test_db_url() -> str | None:
    # Read at import time: the autouse fixture below strips TEAMHUB_* env vars per test.
    url = os.environ.get("TEAMHUB_TEST_DATABASE_URL")
    if url:
        return url
    env_file = BACKEND_DIR / ".env.test"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            key, _, value = line.strip().partition("=")
            if key == "TEAMHUB_TEST_DATABASE_URL" and value:
                return value.strip().strip("'\"")
    return None


TEST_DB_URL = _find_test_db_url()
JWT_KEY = "test-signing-key-0123456789-abcdefghijklmnop"  # gitleaks:allow (fake test value)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("TEAMHUB_"):
            monkeypatch.delenv(key)
    get_settings.cache_clear()


def _raw_dsn(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


def alembic_config(url: str) -> Config:
    cfg = Config()  # no ini file: avoids fileConfig() resetting logging
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


@pytest.fixture(scope="session")
def migrated_db_url() -> Iterator[str]:
    """Test DB URL after ``alembic upgrade head``; DB tests are skipped if unavailable."""
    if not TEST_DB_URL:
        pytest.skip("TEAMHUB_TEST_DATABASE_URL not set and backend/.env.test missing")

    async def _ping() -> None:
        conn = await asyncpg.connect(_raw_dsn(TEST_DB_URL), timeout=5)
        await conn.close()

    try:
        asyncio.run(_ping())
    except Exception:
        pytest.skip("test database unreachable")
    command.upgrade(alembic_config(TEST_DB_URL), "head")
    yield TEST_DB_URL


@pytest.fixture
async def db_url(migrated_db_url: str) -> str:
    """Migrated test DB with all auth tables emptied."""
    conn = await asyncpg.connect(_raw_dsn(migrated_db_url), timeout=5)
    try:
        await conn.execute(
            "TRUNCATE users, auth_sessions, refresh_tokens, otp_challenges, rate_events, "
            "spaces CASCADE"
        )
    finally:
        await conn.close()
    return migrated_db_url


@pytest.fixture
def make_settings(db_url: str):  # type: ignore[no-untyped-def]
    def _make(**overrides: object) -> Settings:
        values: dict[str, object] = {
            "env": "development",
            "database_url": db_url,
            "jwt_signing_key": JWT_KEY,
            "otp_provider": "fake",
            # Most suites log in by phone; production's default is email only.
            "auth_methods": ["email", "phone"],
            "stt_sweep_interval_seconds": 0,
        }
        values.update(overrides)
        return Settings(**values)  # type: ignore[arg-type]

    return _make


@pytest.fixture
async def app_client(make_settings) -> AsyncIterator[httpx.AsyncClient]:  # type: ignore[no-untyped-def]
    app = create_app(make_settings())
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("203.0.113.9", 5000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            c.app = app  # type: ignore[attr-defined]
            yield c
