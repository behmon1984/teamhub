from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from media_helpers import JWT_KEY, WORKER_TOKEN

# Reuse the tenancy test world (two spaces, admin/member/viewer users).
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tenancy"))
from tenancy_helpers import World, build_world  # noqa: E402

from app.config import Settings  # noqa: E402


@pytest.fixture
def make_settings(db_url: str, tmp_path: Path) -> Callable[..., Settings]:
    def _make(**overrides: object) -> Settings:
        values: dict[str, object] = {
            "env": "development",
            "database_url": db_url,
            "jwt_signing_key": JWT_KEY,
            "otp_provider": "fake",
            "auth_methods": ["email", "phone"],
            "media_dir": str(tmp_path / "media"),
            "stt_worker_token": WORKER_TOKEN,
            "stt_sweep_interval_seconds": 0,
        }
        values.update(overrides)
        return Settings(**values)  # type: ignore[arg-type]

    return _make


@pytest.fixture
async def world(app_client: httpx.AsyncClient, db_url: str) -> World:
    return await build_world(app_client, db_url)


@pytest.fixture
def media_dir(app_client: httpx.AsyncClient) -> Path:
    return Path(app_client.app.state.settings.media_dir)  # type: ignore[attr-defined]


@pytest.fixture
def worker() -> dict[str, str]:
    return {"X-Worker-Token": WORKER_TOKEN}
