from __future__ import annotations

import base64
import json
import logging

import httpx
import pytest

from app.auth.otp import FakeOtpProvider, FinnotechOtpProvider, OtpProviderError, build_otp_provider
from app.config import Settings
from app.models import OtpChallenge

CLIENT_ID = "client-id-abc"
CLIENT_SECRET = "client-secret-xyz"
NID = "0012345678"
PHONE = "09123456789"


def _settings(**kw: object) -> Settings:
    return Settings(
        finnotech_client_id=CLIENT_ID,  # type: ignore[arg-type]
        finnotech_client_secret=CLIENT_SECRET,  # type: ignore[arg-type]
        finnotech_nid=NID,  # type: ignore[arg-type]
        **kw,  # type: ignore[arg-type]
    )


class Recorder:
    def __init__(self, verify_status: int = 200, verify_body: dict | None = None) -> None:  # type: ignore[type-arg]
        self.calls: list[httpx.Request] = []
        self.verify_status = verify_status
        self.verify_body = verify_body or {"status": "DONE", "result": {"status": "verified"}}
        self.token_life_ms = 3_600_000

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        if path == "/dev/v2/oauth2/token":
            return httpx.Response(
                200,
                json={
                    "status": "DONE",
                    "result": {
                        "value": f"tok-{len(self.calls)}",
                        "lifeTime": self.token_life_ms,
                        "refreshToken": "r",
                    },
                },
            )
        if path.endswith("/otp/initiate"):
            return httpx.Response(200, json={"status": "DONE", "result": {"traceId": "trace-1"}})
        if path.endswith("/otp/verify"):
            return httpx.Response(self.verify_status, json=self.verify_body)
        return httpx.Response(404)


def _provider(rec: Recorder) -> FinnotechOtpProvider:
    return FinnotechOtpProvider(_settings(), transport=httpx.MockTransport(rec.handler))


async def test_token_and_initiate_calls() -> None:
    rec = Recorder()
    trace = await _provider(rec).initiate(PHONE)
    assert trace == "trace-1"
    token_req, init_req = rec.calls
    assert token_req.method == "POST"
    assert str(token_req.url) == "https://api.finnotech.ir/dev/v2/oauth2/token"
    basic = base64.b64decode(token_req.headers["authorization"].split()[1]).decode()
    assert basic == f"{CLIENT_ID}:{CLIENT_SECRET}"
    assert json.loads(token_req.content) == {
        "grant_type": "client_credentials",
        "nid": NID,
        "scopes": "messaging:otp-initiate:post",
    }
    assert init_req.url.path == f"/messaging/v2/clients/{CLIENT_ID}/otp/initiate"
    assert init_req.headers["authorization"] == "Bearer tok-1"
    assert json.loads(init_req.content) == {
        "identifier": PHONE,
        "method": "sms",
        "purpose": "login",
        "ttl": 120,
    }


async def test_verify_verified_and_scope_token_cache() -> None:
    rec = Recorder()
    p = _provider(rec)
    ch = OtpChallenge(phone=PHONE, trace_id="trace-1")
    assert await p.verify(ch, "123456") is True
    assert await p.verify(ch, "123456") is True
    token_calls = [c for c in rec.calls if c.url.path.endswith("/token")]
    assert len(token_calls) == 1  # cached per scope
    assert json.loads(token_calls[0].content)["scopes"] == "messaging:otp-verify:post"
    verify_req = [c for c in rec.calls if c.url.path.endswith("/otp/verify")][0]
    assert json.loads(verify_req.content) == {"traceId": "trace-1", "otp": "123456"}
    await p.initiate(PHONE)  # other scope -> its own token call
    assert len([c for c in rec.calls if c.url.path.endswith("/token")]) == 2


async def test_token_not_cached_when_lifetime_short() -> None:
    rec = Recorder()
    rec.token_life_ms = 30_000  # below the 60 s margin
    p = _provider(rec)
    ch = OtpChallenge(phone=PHONE, trace_id="t")
    await p.verify(ch, "123456")
    await p.verify(ch, "123456")
    assert len([c for c in rec.calls if c.url.path.endswith("/token")]) == 2


async def test_verify_4xx_is_invalid_not_error() -> None:
    p = _provider(Recorder(verify_status=400, verify_body={"status": "FAILED"}))
    assert await p.verify(OtpChallenge(phone=PHONE, trace_id="t"), "000000") is False


async def test_verify_not_verified_status() -> None:
    p = _provider(Recorder(verify_body={"status": "DONE", "result": {"status": "pending"}}))
    assert await p.verify(OtpChallenge(phone=PHONE, trace_id="t"), "000000") is False


async def test_verify_5xx_is_error_without_secrets(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    p = _provider(Recorder(verify_status=503, verify_body={}))
    with pytest.raises(OtpProviderError) as ei:
        await p.verify(OtpChallenge(phone=PHONE, trace_id="t"), "123456")
    _assert_clean(str(ei.value))
    _assert_clean("\n".join(r.getMessage() for r in caplog.records))


async def test_network_error_has_no_secrets() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect {request.url} {CLIENT_SECRET} {PHONE}")

    p = FinnotechOtpProvider(_settings(), transport=httpx.MockTransport(boom))
    with pytest.raises(OtpProviderError) as ei:
        await p.initiate(PHONE)
    _assert_clean(str(ei.value))
    assert ei.value.__cause__ is None


async def test_token_failure_has_no_secrets() -> None:
    def deny(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": f"bad {CLIENT_SECRET}"})

    p = FinnotechOtpProvider(_settings(), transport=httpx.MockTransport(deny))
    with pytest.raises(OtpProviderError) as ei:
        await p.initiate(PHONE)
    _assert_clean(str(ei.value))


def _assert_clean(text: str) -> None:
    for needle in (CLIENT_ID, CLIENT_SECRET, NID, PHONE):
        assert needle not in text


def test_fake_provider_refuses_production() -> None:
    with pytest.raises(RuntimeError):
        FakeOtpProvider(Settings(env="production", jwt_signing_key="k"))  # type: ignore[arg-type]
    with pytest.raises(RuntimeError):
        build_otp_provider(Settings(env="production", otp_provider="fake"))


def test_provider_defaults() -> None:
    assert Settings().effective_otp_provider == "fake"
    prod = Settings(
        env="production",
        database_url="postgresql+asyncpg://u:p@h/d",  # type: ignore[arg-type]
        jwt_signing_key="k",  # type: ignore[arg-type]
        master_key="m",  # type: ignore[arg-type]
    )
    assert prod.effective_otp_provider == "finnotech"
    assert isinstance(build_otp_provider(Settings()), FakeOtpProvider)
    assert isinstance(build_otp_provider(_settings(otp_provider="finnotech")), FinnotechOtpProvider)


def test_create_app_fails_fast_with_fake_in_production() -> None:
    from app.main import create_app

    with pytest.raises(RuntimeError):
        create_app(
            Settings(  # type: ignore[call-arg]
                env="production",
                otp_provider="fake",
                database_url="postgresql+asyncpg://u:p@127.0.0.1:1/d",  # type: ignore[arg-type]
                jwt_signing_key="k",  # type: ignore[arg-type]
                master_key="m",  # type: ignore[arg-type]
            )
        )


async def test_service_calls_carry_a_fresh_track_id() -> None:
    # Live Finnotech rejects initiate/verify without ?trackId= (400 "trackId is required").
    rec = Recorder()
    provider = _provider(rec)
    trace = await provider.initiate(PHONE)
    await provider.verify(OtpChallenge(phone=PHONE, trace_id=trace), "123456")
    token_req = rec.calls[0]
    service = [r for r in rec.calls if r.url.path.endswith(("/otp/initiate", "/otp/verify"))]
    assert len(service) == 2
    ids = [r.url.params.get("trackId") for r in service]
    assert all(i and len(i) == 32 for i in ids) and ids[0] != ids[1]
    assert "trackId" not in token_req.url.params
