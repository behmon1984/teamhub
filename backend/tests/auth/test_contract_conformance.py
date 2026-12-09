"""Real responses of the auth + /me operations validate against docs/openapi.yaml (THUB-33)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from helpers import PHONE, PHONE2, bearer, login, make_user, provider
from jsonschema import Draft202012Validator, FormatChecker

pytestmark = pytest.mark.usefixtures("db_url")

SPEC = yaml.safe_load(
    (Path(__file__).resolve().parents[3] / "docs" / "openapi.yaml").read_text(encoding="utf-8")
)


def assert_conforms(path: str, method: str, status: int, payload: Any) -> None:
    """Validate ``payload`` against the contract's JSON response schema for the operation."""
    op = SPEC["paths"][path][method]
    schema = op["responses"][str(status)]["content"]["application/json"]["schema"]
    validator = Draft202012Validator(
        {**schema, "components": SPEC["components"]}, format_checker=FormatChecker()
    )
    errors = sorted(e.message for e in validator.iter_errors(payload))
    assert not errors, f"{method.upper()} {path} {status}: {errors}"


async def test_otp_send_conforms_and_is_identical_for_unknown_numbers(
    app_client: httpx.AsyncClient, db_url: str
) -> None:
    await make_user(db_url)
    known = await app_client.post("/v1/auth/otp/send", json={"phone": PHONE})
    unknown = await app_client.post("/v1/auth/otp/send", json={"phone": PHONE2})
    for r in (known, unknown):
        assert r.status_code == 202
        assert_conforms("/v1/auth/otp/send", "post", 202, r.json())
    assert known.json() == unknown.json()


async def test_verify_refresh_me_and_sessions_conform(
    app_client: httpx.AsyncClient, db_url: str
) -> None:
    await make_user(db_url)
    r = await app_client.post("/v1/auth/otp/send", json={"phone": PHONE})
    assert r.status_code == 202
    verify = await app_client.post(
        "/v1/auth/otp/verify",
        json={"phone": PHONE, "code": provider(app_client).codes[PHONE], "device_name": "Pixel"},
    )
    assert verify.status_code == 200
    tokens = verify.json()
    assert_conforms("/v1/auth/otp/verify", "post", 200, tokens)

    refreshed = await app_client.post(
        "/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert refreshed.status_code == 200
    assert_conforms("/v1/auth/refresh", "post", 200, refreshed.json())
    assert refreshed.json()["session_id"] == tokens["session_id"]
    tokens = refreshed.json()

    me = await app_client.get("/v1/me", headers=bearer(tokens))
    assert me.status_code == 200
    assert_conforms("/v1/me", "get", 200, me.json())
    assert me.json() == tokens["user"]

    patched = await app_client.patch(
        "/v1/me",
        json={"name": "New Name", "notification_prefs": {"email": True, "events": ["mention"]}},
        headers=bearer(tokens),
    )
    assert patched.status_code == 200
    assert_conforms("/v1/me", "patch", 200, patched.json())
    prefs = patched.json()["notification_prefs"]
    assert (prefs["email"], prefs["events"]) == (True, ["mention"])
    assert prefs["in_app"] is True  # partial update: untouched fields keep their value
    same = await app_client.get("/v1/notifications/preferences", headers=bearer(tokens))
    assert same.json() == prefs

    bad = await app_client.patch(
        "/v1/me", json={"notification_prefs": {"events": ["nope"]}}, headers=bearer(tokens)
    )
    assert bad.status_code == 422

    sessions = await app_client.get("/v1/me/sessions", headers=bearer(tokens))
    assert sessions.status_code == 200
    assert_conforms("/v1/me/sessions", "get", 200, sessions.json())
    assert [s["id"] for s in sessions.json()["items"]] == [tokens["session_id"]]


async def test_session_without_device_name_still_conforms(
    app_client: httpx.AsyncClient, db_url: str
) -> None:
    await make_user(db_url)
    tokens = await login(app_client)  # no device_name
    sessions = await app_client.get("/v1/me/sessions", headers=bearer(tokens))
    assert_conforms("/v1/me/sessions", "get", 200, sessions.json())
