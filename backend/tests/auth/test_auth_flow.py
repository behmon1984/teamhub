from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from conftest import JWT_KEY
from helpers import PHONE, PHONE2, bearer, login, make_user, provider
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth.tokens import create_access_token
from app.config import Settings

pytestmark = pytest.mark.usefixtures("db_url")


async def _sql(db_url: str, stmt: str, **params: object) -> list[tuple[object, ...]]:
    engine = create_async_engine(db_url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(stmt), params)
            return [tuple(r) for r in result.fetchall()] if result.returns_rows else []
    finally:
        await engine.dispose()


async def test_happy_path(app_client: httpx.AsyncClient, db_url: str) -> None:
    await make_user(db_url)
    r = await app_client.post("/v1/auth/otp/send", json={"phone": PHONE})
    assert r.status_code == 202
    assert r.json() == {"retry_after_seconds": 120}
    code = provider(app_client).codes[PHONE]
    r = await app_client.post(
        "/v1/auth/otp/verify", json={"phone": PHONE, "code": code, "device_name": "Pixel"}
    )
    assert r.status_code == 200
    body = r.json()
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == 900
    assert body["refresh_expires_at"]
    assert body["user"]["notification_prefs"]["in_app"] is True
    assert body["user"]["phone"] == PHONE
    claims = jwt.decode(body["access_token"], JWT_KEY, algorithms=["HS256"], issuer="teamhub")
    assert claims["typ"] == "access"
    assert claims["sub"] == body["user"]["id"]

    me = await app_client.get("/v1/me", headers=bearer(body))
    assert me.status_code == 200
    assert me.json()["id"] == body["user"]["id"]

    upd = await app_client.patch(
        "/v1/me", json={"name": "New Name", "email": None}, headers=bearer(body)
    )
    assert upd.json()["name"] == "New Name"
    assert upd.json()["email"] is None

    sessions = await app_client.get("/v1/me/sessions", headers=bearer(body))
    items = sessions.json()["items"]
    assert len(items) == 1
    assert items[0]["device_name"] == "Pixel"
    assert items[0]["current"] is True
    assert items[0]["id"] == body["session_id"]

    # the code is single-use
    again = await app_client.post("/v1/auth/otp/verify", json={"phone": PHONE, "code": code})
    assert again.status_code == 400
    assert again.json()["code"] == "otp_expired"


async def test_phone_normalisation(app_client: httpx.AsyncClient, db_url: str) -> None:
    await make_user(db_url)
    for raw in ("+989123456789", "00989123456789", "۰۹۱۲۳۴۵۶۷۸۹"):
        await _sql(db_url, "DELETE FROM rate_events")
        r = await app_client.post("/v1/auth/otp/send", json={"phone": raw})
        assert r.status_code == 202
        assert provider(app_client).codes[PHONE]
    bad = await app_client.post("/v1/auth/otp/send", json={"phone": "55555"})
    assert bad.status_code == 422
    assert bad.json()["code"] == "validation_error"
    assert "55555" not in bad.text


async def test_problem_json_shape(app_client: httpx.AsyncClient) -> None:
    r = await app_client.get("/v1/me")
    assert r.status_code == 401
    assert r.headers["content-type"].startswith("application/problem+json")
    body = r.json()
    assert set(body) == {"type", "title", "status", "detail", "code", "request_id"}
    assert body["request_id"]
    missing = await app_client.get("/v1/nope")
    assert missing.status_code == 404
    assert missing.json()["code"] == "not_found"


async def test_no_enumeration(app_client: httpx.AsyncClient, db_url: str) -> None:
    await make_user(db_url)
    known = await app_client.post("/v1/auth/otp/send", json={"phone": PHONE})
    n_before = len(provider(app_client).initiated)
    unknown = await app_client.post("/v1/auth/otp/send", json={"phone": PHONE2})
    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())
    assert len(provider(app_client).initiated) == n_before  # provider not called
    inactive_phone = "09360000000"
    await make_user(db_url, inactive_phone, active=False)
    inactive = await app_client.post("/v1/auth/otp/send", json={"phone": inactive_phone})
    assert inactive.json() == known.json()
    assert inactive_phone not in provider(app_client).codes
    # verify for an unknown phone looks like a wrong code for a known one
    r = await app_client.post("/v1/auth/otp/verify", json={"phone": PHONE2, "code": "123456"})
    assert (r.status_code, r.json()["code"]) == (400, "otp_invalid")


async def test_send_rate_limit_per_phone(app_client: httpx.AsyncClient, db_url: str) -> None:
    await make_user(db_url)
    for _ in range(3):
        assert (
            await app_client.post("/v1/auth/otp/send", json={"phone": PHONE})
        ).status_code == 202
    r = await app_client.post("/v1/auth/otp/send", json={"phone": PHONE})
    assert (r.status_code, r.json()["code"]) == (429, "otp_rate_limited")
    # same limit for an unknown phone: nothing revealed
    for _ in range(3):
        await app_client.post("/v1/auth/otp/send", json={"phone": PHONE2})
    r2 = await app_client.post("/v1/auth/otp/send", json={"phone": PHONE2})
    assert (r2.status_code, r2.json()["code"]) == (429, "otp_rate_limited")


async def test_send_rate_limit_per_ip(app_client: httpx.AsyncClient) -> None:
    for i in range(10):
        r = await app_client.post("/v1/auth/otp/send", json={"phone": f"0936000{i:04d}"})
        assert r.status_code == 202
    r = await app_client.post("/v1/auth/otp/send", json={"phone": "09370000000"})
    assert (r.status_code, r.json()["code"]) == (429, "otp_rate_limited")


async def test_verify_rate_limit_per_ip(app_client: httpx.AsyncClient) -> None:
    for _ in range(10):
        r = await app_client.post("/v1/auth/otp/verify", json={"phone": PHONE, "code": "000000"})
        assert r.status_code == 400
    r = await app_client.post("/v1/auth/otp/verify", json={"phone": PHONE, "code": "000000"})
    assert (r.status_code, r.json()["code"]) == (429, "otp_rate_limited")


async def test_xff_only_trusted_with_setting(make_settings, db_url: str) -> None:  # type: ignore[no-untyped-def]
    from app.main import create_app

    # (hops, xff template, 11th request limited?)
    cases = [
        (0, "198.51.100.{i}, 10.0.0.1", True),  # XFF ignored: all count against the peer
        (2, "198.51.100.{i}, 10.0.0.1", False),  # real client at -2: distinct buckets
        # spoofed leftmost entries, real client fixed at -2: still one bucket -> limited
        (2, "203.0.113.{i}, 198.51.100.7, 10.0.0.1", True),
    ]
    for hops, xff, limited in cases:
        await _sql(db_url, "DELETE FROM rate_events")
        app = create_app(make_settings(trusted_proxy_hops=hops))
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, client=("10.0.0.1", 1))
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                codes = []
                for i in range(11):
                    r = await c.post(
                        "/v1/auth/otp/send",
                        json={"phone": f"0936000{i:04d}"},
                        headers={"X-Forwarded-For": xff.format(i=i)},
                    )
                    codes.append(r.status_code)
        assert (codes[-1] == 429) is limited, (hops, xff)


async def test_wrong_code_and_attempts(app_client: httpx.AsyncClient, db_url: str) -> None:
    await make_user(db_url)
    await app_client.post("/v1/auth/otp/send", json={"phone": PHONE})
    code = provider(app_client).codes[PHONE]
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(4):
        r = await app_client.post("/v1/auth/otp/verify", json={"phone": PHONE, "code": wrong})
        assert (r.status_code, r.json()["code"]) == (400, "otp_invalid")
    r = await app_client.post("/v1/auth/otp/verify", json={"phone": PHONE, "code": wrong})
    assert (r.status_code, r.json()["code"]) == (429, "otp_attempts_exceeded")
    # the challenge is consumed: even the right code no longer works
    r = await app_client.post("/v1/auth/otp/verify", json={"phone": PHONE, "code": code})
    assert (r.status_code, r.json()["code"]) == (400, "otp_expired")


async def test_expired_code(app_client: httpx.AsyncClient, db_url: str) -> None:
    await make_user(db_url)
    await app_client.post("/v1/auth/otp/send", json={"phone": PHONE})
    code = provider(app_client).codes[PHONE]
    await _sql(db_url, "UPDATE otp_challenges SET expires_at = now() - interval '1 second'")
    r = await app_client.post("/v1/auth/otp/verify", json={"phone": PHONE, "code": code})
    assert (r.status_code, r.json()["code"]) == (400, "otp_expired")


async def test_refresh_rotation_and_reuse(app_client: httpx.AsyncClient, db_url: str) -> None:
    await make_user(db_url)
    t1 = await login(app_client)
    r = await app_client.post("/v1/auth/refresh", json={"refresh_token": t1["refresh_token"]})
    assert r.status_code == 200
    t2 = r.json()
    assert t2["refresh_token"] != t1["refresh_token"]
    assert t2["session_id"] == t1["session_id"]
    assert t2["user"]["id"] == t1["user"]["id"]
    assert t2["refresh_expires_at"]
    assert (await app_client.get("/v1/me", headers=bearer(t2))).status_code == 200
    # replay of the old token: family revoked, even the newest token is dead
    r = await app_client.post("/v1/auth/refresh", json={"refresh_token": t1["refresh_token"]})
    assert (r.status_code, r.json()["code"]) == (401, "refresh_reused")
    r = await app_client.post("/v1/auth/refresh", json={"refresh_token": t2["refresh_token"]})
    assert r.status_code == 401
    assert (await app_client.get("/v1/me", headers=bearer(t2))).status_code == 401
    bogus = await app_client.post("/v1/auth/refresh", json={"refresh_token": "x" * 43})
    assert (bogus.status_code, bogus.json()["code"]) == (401, "refresh_invalid")
    stored = await _sql(db_url, "SELECT count(*) FROM refresh_tokens WHERE token_hash = :h", h=b"x")
    assert stored[0][0] == 0
    raw = await _sql(db_url, "SELECT count(*) FROM refresh_tokens")
    assert raw[0][0] == 2  # stored, but only as hashes (see next assertion)
    leaked = await _sql(
        db_url,
        "SELECT count(*) FROM refresh_tokens WHERE token_hash = convert_to(:t, 'UTF8')",
        t=str(t1["refresh_token"]),
    )
    assert leaked[0][0] == 0


async def test_expired_refresh_token(app_client: httpx.AsyncClient, db_url: str) -> None:
    await make_user(db_url)
    t = await login(app_client)
    await _sql(db_url, "UPDATE refresh_tokens SET expires_at = now() - interval '1 second'")
    r = await app_client.post("/v1/auth/refresh", json={"refresh_token": t["refresh_token"]})
    assert (r.status_code, r.json()["code"]) == (401, "refresh_invalid")


async def test_logout_revokes_session(app_client: httpx.AsyncClient, db_url: str) -> None:
    await make_user(db_url)
    t = await login(app_client)
    assert (await app_client.post("/v1/auth/logout", headers=bearer(t))).status_code == 204
    assert (await app_client.get("/v1/me", headers=bearer(t))).status_code == 401
    r = await app_client.post("/v1/auth/refresh", json={"refresh_token": t["refresh_token"]})
    assert r.status_code == 401


async def test_deactivated_user_rejected(app_client: httpx.AsyncClient, db_url: str) -> None:
    await make_user(db_url)
    t = await login(app_client)
    await _sql(db_url, "UPDATE users SET is_active = false")
    assert (await app_client.get("/v1/me", headers=bearer(t))).status_code == 401


async def test_sessions_are_private(app_client: httpx.AsyncClient, db_url: str) -> None:
    await make_user(db_url)
    await make_user(db_url, PHONE2)
    a = await login(app_client, PHONE)
    b = await login(app_client, PHONE2)
    b_sessions = (await app_client.get("/v1/me/sessions", headers=bearer(b))).json()["items"]
    assert len(b_sessions) == 1
    b_sid = b_sessions[0]["id"]
    # A cannot see or delete B's session: 404, and B's session survives
    r = await app_client.delete(f"/v1/me/sessions/{b_sid}", headers=bearer(a))
    assert (r.status_code, r.json()["code"]) == (404, "not_found")
    r = await app_client.delete(f"/v1/me/sessions/{uuid.uuid4()}", headers=bearer(a))
    assert r.status_code == 404
    assert (await app_client.get("/v1/me", headers=bearer(b))).status_code == 200
    # A can revoke own second session
    a2 = await login(app_client, PHONE, "Laptop")
    sessions = (await app_client.get("/v1/me/sessions", headers=bearer(a))).json()["items"]
    assert len(sessions) == 2
    other = next(s for s in sessions if s["device_name"] == "Laptop")
    r = await app_client.delete(f"/v1/me/sessions/{other['id']}", headers=bearer(a))
    assert r.status_code == 204
    assert (await app_client.get("/v1/me", headers=bearer(a2))).status_code == 401
    assert (await app_client.get("/v1/me", headers=bearer(a))).status_code == 200


async def test_jwt_rejections(app_client: httpx.AsyncClient, db_url: str) -> None:
    await make_user(db_url)
    t = await login(app_client)
    claims = jwt.decode(str(t["access_token"]), JWT_KEY, algorithms=["HS256"], issuer="teamhub")

    def hdr(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    none_tok = jwt.encode(claims, None, algorithm="none")
    wrong_key = jwt.encode(claims, "another-key-0123456789-abcdefghijklmnopqrs", algorithm="HS256")
    hs512 = jwt.encode(claims, JWT_KEY, algorithm="HS512")
    no_exp = jwt.encode({k: v for k, v in claims.items() if k != "exp"}, JWT_KEY, algorithm="HS256")
    wrong_typ = jwt.encode({**claims, "typ": "refresh"}, JWT_KEY, algorithm="HS256")
    wrong_iss = jwt.encode({**claims, "iss": "evil"}, JWT_KEY, algorithm="HS256")
    expired = create_access_token(
        Settings(jwt_signing_key=JWT_KEY),  # type: ignore[arg-type]
        uuid.UUID(claims["sub"]),
        uuid.UUID(claims["sid"]),
        now=datetime.now(UTC) - timedelta(hours=1),
    )
    for token in (none_tok, wrong_key, hs512, no_exp, wrong_typ, wrong_iss, expired, "garbage"):
        r = await app_client.get("/v1/me", headers=hdr(token))
        assert r.status_code == 401, token
        assert r.json()["code"] == "invalid_token"
    assert (await app_client.get("/v1/me", headers=bearer(t))).status_code == 200


async def test_no_secrets_or_phone_in_logs(
    app_client: httpx.AsyncClient, db_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await make_user(db_url)
    await app_client.post("/v1/auth/otp/send", json={"phone": PHONE2})
    t = await login(app_client)
    code = provider(app_client).codes[PHONE]
    await app_client.post("/v1/auth/refresh", json={"refresh_token": t["refresh_token"]})
    await app_client.post("/v1/auth/refresh", json={"refresh_token": t["refresh_token"]})
    logged = "\n".join(
        f"{r.getMessage()} {sorted(r.__dict__.items(), key=str)}" for r in caplog.records
    )
    for needle in (PHONE, PHONE2, code, str(t["refresh_token"]), str(t["access_token"]), JWT_KEY):
        assert needle not in logged
    assert "0912***6789" in logged
