"""Email + one-time code login, method configuration, invitations by email and the CLI."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from helpers import PHONE, PHONE2, bearer, login, make_user, provider
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from test_contract_conformance import assert_conforms

from app.auth import ratelimit
from app.auth.email import mask_email, normalize_email
from app.auth.email_otp import FakeEmailSink
from app.cli import main
from app.config import Settings, get_settings
from app.main import create_app

EMAIL = "alice@example.com"
EMAIL2 = "bob@example.com"
BOSS = "boss@example.com"

MakeSettings = Callable[..., Settings]


async def _sql(db_url: str, stmt: str, **params: object) -> list[tuple[Any, ...]]:
    engine = create_async_engine(db_url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(stmt), params)
            return [tuple(r) for r in result.fetchall()] if result.returns_rows else []
    finally:
        await engine.dispose()


async def _user(db_url: str, email: str, *, superadmin: bool = False, active: bool = True) -> None:
    await _sql(
        db_url,
        "INSERT INTO users (email, name, is_superadmin, is_active) VALUES (:e, 'U', :s, :a)",
        e=email,
        s=superadmin,
        a=active,
    )


@asynccontextmanager
async def _client(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("203.0.113.9", 5000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            c.app = app  # type: ignore[attr-defined]
            yield c


@pytest.fixture
async def client(make_settings: MakeSettings) -> AsyncIterator[httpx.AsyncClient]:
    """The default configuration: email login only."""
    async with _client(make_settings(auth_methods=["email"])) as c:
        yield c


def _sink(c: httpx.AsyncClient) -> FakeEmailSink:
    sink = c.app.state.email_sender  # type: ignore[attr-defined]
    assert isinstance(sink, FakeEmailSink)
    return sink


async def _send(c: httpx.AsyncClient, email: str) -> httpx.Response:
    return await c.post("/v1/auth/otp/send", json={"email": email})


async def _verify(c: httpx.AsyncClient, email: str, code: str) -> httpx.Response:
    return await c.post("/v1/auth/otp/verify", json={"email": email, "code": code})


async def _login(c: httpx.AsyncClient, email: str) -> dict[str, Any]:
    assert (await _send(c, email)).status_code == 202
    r = await _verify(c, email, _sink(c).codes[normalize_email(email)])
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


def _wrong(code: str) -> str:
    return "000000" if code != "000000" else "111111"


# ---- login ----------------------------------------------------------------------------


async def test_email_login_end_to_end(client: httpx.AsyncClient, db_url: str) -> None:
    await _user(db_url, "Alice@Example.com")  # stored before normalisation existed
    r = await _send(client, "  ALICE@example.COM ")
    assert (r.status_code, r.json()) == (202, {"retry_after_seconds": 600})
    assert _sink(client).sent == [EMAIL]
    code = _sink(client).codes[EMAIL]
    assert len(code) == 6 and code.isdigit()
    stored = await _sql(db_url, "SELECT phone, email, code_hash, trace_id FROM otp_challenges")
    assert stored[0][0] is None and stored[0][1] == EMAIL
    assert code.encode() != bytes(stored[0][2]) and len(stored[0][2]) == 32

    r = await _verify(client, "alice@EXAMPLE.com", code)
    assert r.status_code == 200, r.text
    tokens = r.json()
    assert_conforms("/v1/auth/otp/verify", "post", 200, tokens)
    assert tokens["user"]["phone"] is None
    me = await client.get("/v1/me", headers=bearer(tokens))
    assert_conforms("/v1/me", "get", 200, me.json())
    refreshed = await client.post(
        "/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert refreshed.status_code == 200
    # single use
    again = await _verify(client, EMAIL, code)
    assert (again.status_code, again.json()["code"]) == (400, "otp_expired")


async def test_unknown_and_inactive_email_get_the_same_answer_and_no_mail(
    client: httpx.AsyncClient, db_url: str
) -> None:
    await _user(db_url, EMAIL)
    await _user(db_url, "gone@example.com", active=False)
    known = await _send(client, EMAIL)
    for other in (EMAIL2, "gone@example.com"):
        r = await _send(client, other)
        assert (r.status_code, r.json()) == (known.status_code, known.json())
    assert _sink(client).sent == [EMAIL]
    r = await _verify(client, EMAIL2, "123456")
    assert (r.status_code, r.json()["code"]) == (400, "otp_invalid")


async def test_wrong_code_lockout(client: httpx.AsyncClient, db_url: str) -> None:
    await _user(db_url, EMAIL)
    await _send(client, EMAIL)
    code = _sink(client).codes[EMAIL]
    for _ in range(4):
        r = await _verify(client, EMAIL, _wrong(code))
        assert (r.status_code, r.json()["code"]) == (400, "otp_invalid")
    r = await _verify(client, EMAIL, _wrong(code))
    assert (r.status_code, r.json()["code"]) == (429, "otp_attempts_exceeded")
    r = await _verify(client, EMAIL, code)
    assert (r.status_code, r.json()["code"]) == (400, "otp_expired")


async def test_expired_and_superseded_codes(client: httpx.AsyncClient, db_url: str) -> None:
    await _user(db_url, EMAIL)
    await _send(client, EMAIL)
    first = _sink(client).codes[EMAIL]
    await _send(client, EMAIL)
    second = _sink(client).codes[EMAIL]
    if first != second:
        r = await _verify(client, EMAIL, first)
        assert (r.status_code, r.json()["code"]) == (400, "otp_invalid")
    await _sql(db_url, "UPDATE otp_challenges SET expires_at = now() - interval '1 second'")
    r = await _verify(client, EMAIL, second)
    assert (r.status_code, r.json()["code"]) == (400, "otp_expired")


async def test_send_rate_limits(client: httpx.AsyncClient, db_url: str) -> None:
    await _user(db_url, EMAIL)
    for _ in range(3):
        assert (await _send(client, EMAIL)).status_code == 202
    r = await _send(client, "ALICE@example.com")  # same identifier, other spelling
    assert (r.status_code, r.json()["code"]) == (429, "otp_rate_limited")
    assert len(_sink(client).sent) == 3
    # per IP: 3 are used up, so 7 more addresses pass and the next is refused
    for i in range(7):
        assert (await _send(client, f"u{i}@example.com")).status_code == 202
    r = await _send(client, "last@example.com")
    assert (r.status_code, r.json()["code"]) == (429, "otp_rate_limited")
    keys = await _sql(db_url, "SELECT key FROM rate_events")
    assert not any("@" in k for (k,) in keys)


async def test_verify_rate_limit_per_ip(client: httpx.AsyncClient) -> None:
    for _ in range(10):
        assert (await _verify(client, EMAIL, "000000")).status_code == 400
    r = await _verify(client, EMAIL, "000000")
    assert (r.status_code, r.json()["code"]) == (429, "otp_rate_limited")


async def test_no_code_or_address_in_logs(
    client: httpx.AsyncClient, db_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="app")
    await _user(db_url, EMAIL)
    await _send(client, EMAIL2)
    await _login(client, EMAIL)
    logged = "\n".join(
        f"{r.getMessage()} {sorted(r.__dict__.items(), key=str)}" for r in caplog.records
    )
    for needle in (EMAIL, EMAIL2, _sink(client).codes[EMAIL]):
        assert needle not in logged
    assert "a***@example.com" in logged


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"phone": PHONE, "email": EMAIL},
        {"email": "no-at-sign"},
        {"email": "a@nodot"},
        {"email": "a@b@example.com"},
        {"email": "@other.org"},
        {"email": "a,b@example.com"},
        {"email": "a@example.com\r\nBcc: x@example.com"},
        {"email": "x" * 250 + "@a.co"},
    ],
)
async def test_bad_identifiers_are_422(client: httpx.AsyncClient, body: dict[str, str]) -> None:
    for path, extra in (("send", {}), ("verify", {"code": "123456"})):
        r = await client.post(f"/v1/auth/otp/{path}", json={**body, **extra})
        assert (r.status_code, r.json()["code"]) == (422, "validation_error"), r.text
        for value in body.values():
            assert value not in r.text


def test_email_helpers() -> None:
    assert normalize_email("  A.b+c@Sub.Example.ORG ") == "a.b+c@sub.example.org"
    assert mask_email("alice@example.com") == "a***@example.com"
    assert mask_email("junk") == "***"
    for bad in ("a@.com", "a@com.", "a@b..c", "a b@example.com", "<a@example.com>"):
        with pytest.raises(ValueError):
            normalize_email(bad)


# ---- method configuration -------------------------------------------------------------


async def test_disabled_method_and_methods_endpoint(client: httpx.AsyncClient, db_url: str) -> None:
    await make_user(db_url)
    r = await client.get("/v1/auth/methods")
    assert (r.status_code, r.json()) == (200, {"methods": ["email"]})
    assert_conforms("/v1/auth/methods", "get", 200, r.json())
    for path, body in (
        ("send", {"phone": PHONE}),
        ("verify", {"phone": PHONE, "code": "123456"}),
    ):
        r = await client.post(f"/v1/auth/otp/{path}", json=body)
        assert (r.status_code, r.json()["code"]) == (422, "auth_method_disabled")
    assert await _sql(db_url, "SELECT count(*) FROM rate_events") == [(0,)]


async def test_email_disabled_when_phone_only(make_settings: MakeSettings) -> None:
    async with _client(make_settings(auth_methods=["phone"])) as c:
        assert (await c.get("/v1/auth/methods")).json() == {"methods": ["phone"]}
        r = await _send(c, EMAIL)
        assert (r.status_code, r.json()["code"]) == (422, "auth_method_disabled")


async def test_phone_still_works_with_both_methods_from_env(
    db_url: str, make_settings: MakeSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEAMHUB_AUTH_METHODS", "phone, email")
    assert Settings().auth_methods == ["phone", "email"]
    monkeypatch.setenv("TEAMHUB_AUTH_METHODS", "email,phone")
    settings = make_settings()
    values = settings.model_dump(exclude_unset=True)
    values.pop("auth_methods")
    await make_user(db_url)
    async with _client(Settings(**values)) as c:
        assert (await c.get("/v1/auth/methods")).json() == {"methods": ["email", "phone"]}
        tokens = await login(c, PHONE)
        assert tokens["user"]["phone"] == PHONE  # type: ignore[index]


def test_auth_methods_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings().auth_methods == ["email"]
    monkeypatch.setenv("TEAMHUB_AUTH_METHODS", '["phone"]')
    assert Settings().auth_methods == ["phone"]
    for bad in ("", " , ", "sms", "email,fax"):
        monkeypatch.setenv("TEAMHUB_AUTH_METHODS", bad)
        with pytest.raises(ValueError):
            Settings()


def _prod(**kw: object) -> Settings:
    return Settings(
        env="production",
        database_url="postgresql+asyncpg://u:p@127.0.0.1:1/d",  # type: ignore[arg-type]
        jwt_signing_key="k",  # type: ignore[arg-type]
        master_key="m",  # type: ignore[arg-type]
        **kw,  # type: ignore[arg-type]
    )


def test_production_fails_fast_without_mail_config() -> None:
    sender = "TeamHub <noreply@example.com>"
    for kw, named in (
        ({}, "TEAMHUB_EMAIL_FROM"),
        ({"email_from": sender}, "TEAMHUB_RESEND_API_KEY_FILE"),
        ({"resend_api_key": "re_x"}, "TEAMHUB_EMAIL_FROM"),
        ({"email_from": sender, "email_backend": "smtp"}, "TEAMHUB_SMTP_PASSWORD_FILE"),
    ):
        with pytest.raises(RuntimeError, match=named):
            create_app(_prod(**kw))
    create_app(_prod(email_from=sender, resend_api_key="re_x"))
    create_app(
        _prod(
            email_from=sender,
            email_backend="smtp",
            smtp_host="smtp.example.com",
            smtp_username="u",
            smtp_password="p",
        )
    )
    create_app(_prod(auth_methods=["phone"]))  # no mail needed
    with pytest.raises(RuntimeError):
        FakeEmailSink(_prod())


# ---- invitations and member views ------------------------------------------------------


async def _admin_and_space(c: httpx.AsyncClient, db_url: str) -> tuple[dict[str, str], str]:
    await _user(db_url, BOSS, superadmin=True)
    admin = bearer(await _login(c, BOSS))
    r = await c.post("/v1/admin/spaces", json={"name": "S"}, headers=admin)
    return admin, r.json()["id"]


async def test_invitation_by_email_is_accepted_on_first_login(
    client: httpx.AsyncClient, db_url: str
) -> None:
    admin, space = await _admin_and_space(client, db_url)
    url = f"/v1/admin/spaces/{space}/invitations"
    invite = {"email": "New.Person@Example.com", "role": "member"}
    r = await client.post(url, json=invite, headers=admin)
    assert r.status_code == 201, r.text
    inv = r.json()
    assert_conforms("/v1/admin/spaces/{space_id}/invitations", "post", 201, inv)
    new = "new.person@example.com"
    assert (inv["email"], inv["phone"], inv["status"]) == (new, None, "pending")
    again = {"email": "NEW.person@example.com", "role": "viewer"}
    dup = await client.post(url, json=again, headers=admin)
    assert (dup.status_code, dup.json()["code"]) == (409, "conflict")

    tokens = await _login(client, "NEW.PERSON@example.com")
    assert tokens["user"]["name"] == "new.person"  # not the whole address
    listing = (await client.get(url, headers=admin)).json()
    assert_conforms("/v1/admin/spaces/{space_id}/invitations", "get", 200, listing)
    assert [i["status"] for i in listing["items"]] == ["accepted"]
    mine = (await client.get("/v1/spaces", headers=bearer(tokens))).json()["items"]
    assert [s["id"] for s in mine] == [space]

    members = (await client.get(f"/v1/admin/spaces/{space}/members", headers=admin)).json()
    assert_conforms("/v1/admin/spaces/{space_id}/members", "get", 200, members)
    assert [(m["email"], m["phone"]) for m in members["items"]] == [(new, None)]
    # outside the superadmin views an email is never listed
    seen = await client.get(f"/v1/spaces/{space}/members", headers=bearer(tokens))
    assert "@" not in seen.text
    # the admin surface stays invisible to members
    r = await client.post(url, json={"email": EMAIL2, "role": "admin"}, headers=bearer(tokens))
    assert (r.status_code, r.json()["code"]) == (404, "not_found")


async def test_pending_email_invitations_are_matched_case_insensitively(
    client: httpx.AsyncClient, db_url: str
) -> None:
    admin, space = await _admin_and_space(client, db_url)
    await client.post(
        f"/v1/admin/spaces/{space}/invitations",
        json={"email": EMAIL, "role": "member"},
        headers=admin,
    )
    await _sql(db_url, "UPDATE invitations SET email = upper(email)")
    await _login(client, EMAIL)
    assert await _sql(db_url, "SELECT count(*) FROM invitations WHERE accepted_at IS NULL") == [
        (0,)
    ]


async def test_revoke_touches_only_the_invited_user(
    make_settings: MakeSettings, db_url: str
) -> None:
    async with _client(make_settings()) as c:
        admin, space = await _admin_and_space(c, db_url)
        url = f"/v1/admin/spaces/{space}/invitations"
        ids = {}
        for body in ({"email": EMAIL}, {"email": EMAIL2}, {"phone": PHONE}):
            r = await c.post(url, json={**body, "role": "member"}, headers=admin)
            ids[next(iter(body.values()))] = r.json()["id"]
        for target in (PHONE, EMAIL):
            r = await c.delete(f"/v1/admin/invitations/{ids[target]}", headers=admin)
            assert r.status_code == 204
        members = (await c.get(f"/v1/admin/spaces/{space}/members", headers=admin)).json()
        assert [m["email"] for m in members["items"]] == [EMAIL2]


async def test_invitation_needs_exactly_one_identifier(
    client: httpx.AsyncClient, db_url: str
) -> None:
    admin, space = await _admin_and_space(client, db_url)
    for body in ({}, {"phone": PHONE, "email": EMAIL}, {"email": "nope"}):
        r = await client.post(
            f"/v1/admin/spaces/{space}/invitations",
            json={**body, "role": "member"},
            headers=admin,
        )
        assert (r.status_code, r.json()["code"]) == (422, "validation_error")


async def test_patch_me_cannot_change_the_email(client: httpx.AsyncClient, db_url: str) -> None:
    await _user(db_url, EMAIL)
    await _user(db_url, EMAIL2)
    who = bearer(await _login(client, EMAIL))
    # another user's, a free one, removal and junk all get the same answer
    for value in (EMAIL2, "carol@example.com", None, "junk", ""):
        r = await client.patch("/v1/me", json={"email": value, "name": "Changed"}, headers=who)
        assert (r.status_code, r.json()["code"]) == (422, "email_change_not_allowed"), value
        assert_conforms("/v1/me", "patch", 200, (await client.get("/v1/me", headers=who)).json())
    me = (await client.get("/v1/me", headers=who)).json()
    assert (me["email"], me["name"]) == (EMAIL, "U")  # nothing else was applied either
    r = await client.patch(
        "/v1/me", json={"email": " Alice@Example.com ", "name": "Changed"}, headers=who
    )
    assert (r.status_code, r.json()["email"], r.json()["name"]) == (200, EMAIL, "Changed")


async def test_patch_me_cannot_add_an_email_to_a_phone_user(
    make_settings: MakeSettings, db_url: str
) -> None:
    await make_user(db_url)
    async with _client(make_settings()) as c:
        who = bearer(await login(c, PHONE))
        r = await c.patch("/v1/me", json={"email": EMAIL}, headers=who)
        assert (r.status_code, r.json()["code"]) == (422, "email_change_not_allowed")
        assert (await c.patch("/v1/me", json={"email": None}, headers=who)).status_code == 200


# ---- failure cap, lifetimes, invitations of both identifiers ---------------------------


async def _forget_request_limits(db_url: str) -> None:
    """Clear the send and per-IP limits, keeping the per-identifier failure count."""
    await _sql(db_url, "DELETE FROM rate_events WHERE bucket NOT LIKE 'otp_verify_fail_%'")


@pytest.mark.parametrize("kind", ["email", "phone"])
async def test_wrong_codes_are_capped_across_challenges(
    make_settings: MakeSettings, db_url: str, kind: str
) -> None:
    value, other = (EMAIL, EMAIL2) if kind == "email" else (PHONE, PHONE2)
    for who in (value, other):
        if kind == "email":
            await _user(db_url, who)
        else:
            await make_user(db_url, who)
    async with _client(make_settings()) as c:
        codes = _sink(c).codes if kind == "email" else provider(c).codes

        async def send(who: str) -> str:
            await _forget_request_limits(db_url)
            assert (await c.post("/v1/auth/otp/send", json={kind: who})).status_code == 202
            return codes[who]

        async def verify(who: str, code: str) -> tuple[int, str | None]:
            r = await c.post("/v1/auth/otp/verify", json={kind: who, "code": code})
            return r.status_code, r.json().get("code")

        # 9 wrong codes over three challenges: still allowed in, and success does not count
        for tries in (4, 4, 1):
            code = await send(value)
            for _ in range(tries):
                assert await verify(value, _wrong(code)) == (400, "otp_invalid")
        assert (await verify(value, code))[0] == 200
        code = await send(value)
        assert await verify(value, _wrong(code)) == (400, "otp_invalid")  # the 10th
        # now even the right code of a brand new challenge is refused
        assert await verify(value, code) == (429, "otp_attempts_exceeded")
        code = await send(value)
        assert await verify(value, code) == (429, "otp_attempts_exceeded")
        # other identifiers are unaffected
        assert (await verify(other, await send(other)))[0] == 200
        # refused attempts are not counted, and the block ends with the hour
        count = "SELECT count(*) FROM rate_events WHERE bucket = :b"
        assert await _sql(db_url, count, b=f"otp_verify_fail_{kind}") == [(10,)]
        await _sql(db_url, "UPDATE rate_events SET created_at = now() - interval '61 minutes'")
        assert (await verify(value, await send(value)))[0] == 200


async def test_parallel_wrong_codes_cannot_pass_the_cap(
    client: httpx.AsyncClient, db_url: str
) -> None:
    await _user(db_url, EMAIL)
    await _send(client, EMAIL)
    await _sql(
        db_url,
        "INSERT INTO rate_events (bucket, key) "
        "SELECT 'otp_verify_fail_email', :k FROM generate_series(1, 9)",
        k=ratelimit.key_for(EMAIL),
    )
    wrong = _wrong(_sink(client).codes[EMAIL])
    results = await asyncio.gather(*(_verify(client, EMAIL, wrong) for _ in range(5)))
    assert sorted(r.status_code for r in results) == [400, 429, 429, 429, 429]


async def test_code_lifetime_depends_on_the_method(
    make_settings: MakeSettings, db_url: str
) -> None:
    await _user(db_url, EMAIL)
    await make_user(db_url)
    lifetime = (
        "SELECT round(extract(epoch FROM expires_at - created_at))::int FROM otp_challenges "
        "ORDER BY created_at DESC LIMIT 1"
    )
    for ttl, settings in ((600, make_settings()), (900, make_settings(email_otp_ttl_seconds=900))):
        async with _client(settings) as c:
            for body, expected in (({"email": EMAIL}, ttl), ({"phone": PHONE}, 120)):
                r = await c.post("/v1/auth/otp/send", json=body)
                assert r.json() == {"retry_after_seconds": expected}
                assert abs((await _sql(db_url, lifetime))[0][0] - expected) <= 5
            unknown = await _send(c, EMAIL2)
            assert unknown.json() == {"retry_after_seconds": ttl}


@pytest.mark.parametrize("kind", ["email", "phone"])
async def test_login_accepts_invitations_for_both_identifiers(
    make_settings: MakeSettings, db_url: str, kind: str
) -> None:
    await _user(db_url, BOSS, superadmin=True)
    await make_user(db_url)
    await _sql(db_url, "UPDATE users SET email = 'Alice@Example.com' WHERE phone = :p", p=PHONE)
    async with _client(make_settings()) as c:
        admin = bearer(await _login(c, BOSS))
        for body in ({"email": EMAIL}, {"phone": PHONE}, {"email": EMAIL2}, {"phone": PHONE2}):
            space = await c.post("/v1/admin/spaces", json={"name": "S"}, headers=admin)
            r = await c.post(
                f"/v1/admin/spaces/{space.json()['id']}/invitations",
                json={**body, "role": "member"},
                headers=admin,
            )
            assert (r.status_code, r.json()["status"]) == (201, "pending"), r.text
        await _sql(db_url, "UPDATE invitations SET email = upper(email)")
        if kind == "email":
            await _login(c, EMAIL)
        else:
            await login(c, PHONE)
    rows = await _sql(
        db_url,
        "SELECT coalesce(lower(email), phone), accepted_at IS NOT NULL FROM invitations",
    )
    assert dict(rows) == {EMAIL: True, PHONE: True, EMAIL2: False, PHONE2: False}


# ---- CLI -------------------------------------------------------------------------------


async def test_cli_create_superadmin_by_email(
    db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TEAMHUB_DATABASE_URL", db_url)
    get_settings.cache_clear()
    for email in ("Boss@Example.com", "boss@example.com"):
        args = ["create-superadmin", "--email", email, "--name", "Boss"]
        assert await asyncio.to_thread(main, args) == 0
    assert capsys.readouterr().out.split() == ["created", "exists"]
    rows = await _sql(db_url, "SELECT phone, email, is_superadmin FROM users")
    assert rows == [(None, BOSS, True)]
    for bad in (
        ["create-superadmin", "--name", "x"],
        ["create-superadmin", "--name", "x", "--phone", PHONE, "--email", EMAIL],
    ):
        with pytest.raises(SystemExit):
            await asyncio.to_thread(main, bad)
    bad_email = ["create-superadmin", "--name", "x", "--email", "nope"]
    assert await asyncio.to_thread(main, bad_email) == 2


async def test_cli_set_email(
    db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TEAMHUB_DATABASE_URL", db_url)
    get_settings.cache_clear()
    await make_user(db_url)
    await _user(db_url, "Taken@Example.com")

    async def run(phone: str, email: str) -> int:
        return await asyncio.to_thread(main, ["set-email", "--phone", phone, "--email", email])

    assert await run(PHONE, "Alice@Example.com") == 0
    assert await run(PHONE, EMAIL) == 0
    assert await run(PHONE, "taken@example.com") == 1
    assert await run("09350000000", EMAIL2) == 1
    out = capsys.readouterr()
    assert out.out.splitlines() == ["set: a***@example.com", "unchanged: a***@example.com"]
    assert "taken@" not in out.err and PHONE not in out.err
    rows = await _sql(db_url, "SELECT email FROM users WHERE phone = :p", p=PHONE)
    assert rows == [(EMAIL,)]
