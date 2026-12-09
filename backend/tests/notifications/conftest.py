from __future__ import annotations

import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest

TESTS = Path(__file__).resolve().parents[1]
for sub in ("tenancy", "plane_sync", "media", "messaging", "work_items", "notifications"):
    sys.path.insert(0, str(TESTS / sub))

from media_helpers import JWT_KEY, WORKER_TOKEN  # noqa: E402
from notif_helpers import Resend  # noqa: E402
from plane_helpers import MASTER_KEY, FakePlane, no_sleep  # noqa: E402
from plane_world import SECRET_B, PlaneWorld, link  # noqa: E402
from tenancy_helpers import build_world  # noqa: E402
from wi_helpers import WiWorld  # noqa: E402

from app.config import Settings  # noqa: E402
from app.notifications import mailer, push, runtime  # noqa: E402
from app.plane_sync.service import PlaneEnv  # noqa: E402

FAKE_VAPID_PUBLIC = "BFakePublicKeyForTests"


def _vapid_pem(tmp: Path) -> str:
    path = tmp / "vapid.pem"
    subprocess.run(  # noqa: S603
        ["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(path)],  # noqa: S607
        check=True,
        capture_output=True,
    )
    return path.read_text()


@pytest.fixture
def plane() -> FakePlane:
    return FakePlane()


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
            "master_key": MASTER_KEY,
            "stt_worker_token": WORKER_TOKEN,
            "stt_sweep_interval_seconds": 0,
            "plane_requests_per_minute": 600,
            "plane_base_url": "https://plane.test",
            "email_from": "TeamHub <noreply@teamhub.test>",
            "resend_api_key": "re_test_key",
            "public_base_url": "https://app.teamhub.test",
            "vapid_private_key": _vapid_pem(tmp_path),
            "vapid_public_key": FAKE_VAPID_PUBLIC,
            "vapid_subject": "mailto:ops@teamhub.test",
        }
        values.update(overrides)
        return Settings(**values)  # type: ignore[arg-type]

    return _make


@pytest.fixture
def resend() -> Resend:
    return Resend()


@pytest.fixture
async def ww(
    app_client: httpx.AsyncClient,
    plane: FakePlane,
    db_url: str,
    resend: Resend,
) -> AsyncIterator[WiWorld]:
    app = app_client.app  # type: ignore[attr-defined]
    env = PlaneEnv(app.state.settings, transport=plane.transport(), sleep=no_sleep)
    app.state.plane_env = env
    rt = runtime.get_runtime()
    assert rt is not None and rt.app is app
    rt.http_transport = httpx.MockTransport(resend.handler)
    mailer.reset_warnings()
    push.reset_warnings()
    world = await build_world(app_client, db_url)
    project = str(uuid.uuid4())
    plane.add_project(project)
    await world.admin_ok(
        "PATCH", f"/v1/admin/projects/{world.proj_a}", 200, json={"plane_project_id": project}
    )
    pw = PlaneWorld(
        world, plane, env, app.state.settings, app.state.sessionmaker, plane_project_a=project
    )
    await link(pw, world.space_a)
    await link(pw, world.space_b, SECRET_B)
    plane.requests.clear()
    channels = {}
    for who, space in ((world.a1, world.space_a), (world.b1, world.space_b)):
        r = await world.call("GET", f"/v1/spaces/{space}/channels", who)
        for ch in r.json()["items"]:
            channels[ch["project_id"] or f"general-{space}"] = ch["id"]
    yield WiWorld(pw=pw, channels=channels)
    await runtime.drain()
