"""Verify must answer the same for registered and unregistered identifiers."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from helpers import PHONE, PHONE2, make_user, provider
from test_email_login import (
    EMAIL,
    EMAIL2,
    _client,
    _forget_request_limits,
    _sink,
    _sql,
    _user,
    _wrong,
)

from app.auth.otp import FakeOtpProvider, OtpProviderError
from app.config import Settings
from app.models import OtpChallenge

MakeSettings = Callable[..., Settings]

INVALID = (400, "otp_invalid")
EXCEEDED = (429, "otp_attempts_exceeded")
EXPIRED = (400, "otp_expired")
SENT = (202, None)


class _NoVerify(FakeOtpProvider):
    async def verify(self, challenge: OtpChallenge, code: str) -> bool:
        pytest.fail("provider.verify must not be called for a decoy challenge")


class _InitiateFails(_NoVerify):
    async def initiate(self, phone: str) -> str | None:
        raise OtpProviderError("down")


@pytest.mark.parametrize("kind", ["email", "phone"])
async def test_registered_and_unregistered_answer_alike(
    make_settings: MakeSettings, db_url: str, kind: str
) -> None:
    known, unknown = (EMAIL, EMAIL2) if kind == "email" else (PHONE, PHONE2)
    if kind == "email":
        await _user(db_url, known)
    else:
        await make_user(db_url, known)
    async with _client(make_settings()) as c:
        codes = _sink(c).codes if kind == "email" else provider(c).codes

        async def run(who: str) -> list[tuple[int, str | None]]:
            seen: list[tuple[int, str | None]] = []

            async def call(path: str, **body: str) -> None:
                await _forget_request_limits(db_url)
                r = await c.post(f"/v1/auth/otp/{path}", json={kind: who, **body})
                seen.append((r.status_code, r.json().get("code")))

            for wrongs in (6, 1):
                await call("send")
                for _ in range(wrongs):
                    await call("verify", code=_wrong(codes.get(who, "")))
            return seen

        expected = [SENT, *[INVALID] * 4, EXCEEDED, EXPIRED, SENT, INVALID]
        assert await run(known) == expected
        assert await run(unknown) == expected
        assert unknown not in codes
    count = "SELECT count(*) FROM rate_events WHERE bucket = :b GROUP BY key"
    assert await _sql(db_url, count, b=f"otp_verify_fail_{kind}") == [(6,), (6,)]


@pytest.mark.parametrize("kind", ["email", "phone"])
async def test_unknown_identifier_gets_a_decoy_without_secrets(
    make_settings: MakeSettings, db_url: str, kind: str
) -> None:
    who = EMAIL if kind == "email" else PHONE
    async with _client(make_settings()) as c:
        stub = _NoVerify(make_settings())
        c.app.state.otp_provider = stub  # type: ignore[attr-defined]
        for _ in range(2):
            assert (await c.post("/v1/auth/otp/send", json={kind: who})).status_code == 202
        r = await c.post("/v1/auth/otp/verify", json={kind: who, "code": "123456"})
        assert (r.status_code, r.json()["code"]) == INVALID
        assert stub.initiated == []
        assert _sink(c).sent == []
    rows = await _sql(
        db_url,
        "SELECT coalesce(email, phone), code_hash, trace_id, consumed_at IS NULL "
        "FROM otp_challenges ORDER BY created_at",
    )
    assert rows == [(who, None, None, False), (who, None, None, True)]


async def test_failed_sms_initiate_looks_like_an_unknown_phone(
    make_settings: MakeSettings, db_url: str
) -> None:
    await make_user(db_url)
    async with _client(make_settings()) as c:
        c.app.state.otp_provider = _InitiateFails(make_settings())  # type: ignore[attr-defined]
        for who in (PHONE, PHONE2):
            assert (await c.post("/v1/auth/otp/send", json={"phone": who})).status_code == 202
            r = await c.post("/v1/auth/otp/verify", json={"phone": who, "code": "123456"})
            assert (r.status_code, r.json()["code"]) == INVALID
