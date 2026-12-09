"""OTP providers: Finnotech (production) and a fake one for dev/test."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
import uuid
from typing import Any, Protocol

import httpx
from pydantic import SecretStr

from app.config import Settings
from app.models import OtpChallenge

OTP_TTL_SECONDS = 120
_TIMEOUT = 20.0
_TOKEN_MARGIN_S = 60
_SCOPE_INITIATE = "messaging:otp-initiate:post"
_SCOPE_VERIFY = "messaging:otp-verify:post"


class OtpProviderError(Exception):
    """Provider unreachable / misconfigured. Messages never carry secrets or phones."""


class OtpProvider(Protocol):
    async def initiate(self, phone: str) -> str | None:
        """Start an OTP for ``phone``; returns the provider trace id (or None)."""
        ...

    async def verify(self, challenge: OtpChallenge, code: str) -> bool:
        """True if ``code`` is right for ``challenge``; raises OtpProviderError on outage."""
        ...


def _hash_code(code: str, salt: str) -> bytes:
    return hashlib.sha256(f"{salt}:{code}".encode()).digest()


class FakeOtpProvider:
    """Dev/test provider. Stores only a hash on the challenge; the code is readable
    from the provider object (``codes``) so tests/dev tooling can complete a login."""

    def __init__(self, settings: Settings) -> None:
        if settings.is_production:
            raise RuntimeError("the fake OTP provider must not be used when TEAMHUB_ENV=production")
        self.codes: dict[str, str] = {}
        self.initiated: list[str] = []
        self._hashes: dict[str, bytes] = {}

    async def initiate(self, phone: str) -> str | None:
        code = f"{secrets.randbelow(10**6):06d}"
        trace_id = f"fake-{secrets.token_hex(8)}"
        self.codes[phone] = code
        self.initiated.append(phone)
        self._hashes[trace_id] = _hash_code(code, trace_id)
        return trace_id

    def code_hash_for(self, trace_id: str) -> bytes | None:
        return self._hashes.get(trace_id)

    async def verify(self, challenge: OtpChallenge, code: str) -> bool:
        if challenge.code_hash is None or challenge.trace_id is None:
            return False
        return hmac.compare_digest(challenge.code_hash, _hash_code(code, challenge.trace_id))


class FinnotechOtpProvider:
    """Finnotech SMS-OTP. The code is never stored."""

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        # Credentials are checked per call, not here: the API must still boot (and serve
        # everything else) before the Finnotech secrets are installed.
        self._client_id_s = settings.finnotech_client_id
        self._client_secret_s = settings.finnotech_client_secret
        self._nid_s = settings.finnotech_nid
        self._base = settings.finnotech_base_url.rstrip("/")
        self._transport = transport
        self._tokens: dict[str, tuple[str, float]] = {}

    async def _post(
        self,
        step: str,
        path: str,
        *,
        json: dict[str, Any],
        headers: dict[str, str] | None = None,
        auth: tuple[str, str] | None = None,
        track: bool = False,
    ) -> httpx.Response:
        # Finnotech service calls (not the token call) require a fresh ``trackId`` query
        # parameter; without it they fail with 400 VALIDATION_ERROR "trackId is required".
        params = {"trackId": uuid.uuid4().hex} if track else None
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT, transport=self._transport) as http:
                if auth is None:
                    return await http.post(
                        self._base + path, json=json, headers=headers, params=params
                    )
                return await http.post(
                    self._base + path, json=json, headers=headers, auth=auth, params=params
                )
        except httpx.HTTPError as exc:
            # No chaining: httpx messages can include the URL (which holds the client id).
            raise OtpProviderError(f"finnotech {step} unreachable ({type(exc).__name__})") from None

    @property
    def _client_id(self) -> SecretStr:
        return self._need(self._client_id_s)

    @property
    def _client_secret(self) -> SecretStr:
        return self._need(self._client_secret_s)

    @property
    def _nid(self) -> SecretStr:
        return self._need(self._nid_s)

    @staticmethod
    def _need(value: SecretStr | None) -> SecretStr:
        if value is None:
            raise OtpProviderError("finnotech credentials are not configured")
        return value

    async def _token(self, scope: str) -> str:
        cached = self._tokens.get(scope)
        if cached is not None and cached[1] > time.monotonic():
            return cached[0]
        resp = await self._post(
            "token",
            "/dev/v2/oauth2/token",
            json={
                "grant_type": "client_credentials",
                "nid": self._nid.get_secret_value(),
                "scopes": scope,
            },
            auth=(self._client_id.get_secret_value(), self._client_secret.get_secret_value()),
        )
        result = _result(resp, "token")
        try:
            value = str(result["value"])
            life_s = float(result["lifeTime"]) / 1000.0
        except (KeyError, TypeError, ValueError):
            raise OtpProviderError("finnotech token response malformed") from None
        ttl = life_s - _TOKEN_MARGIN_S
        if ttl > 0:
            self._tokens[scope] = (value, time.monotonic() + ttl)
        return value

    def _path(self, op: str) -> str:
        return f"/messaging/v2/clients/{self._client_id.get_secret_value()}/otp/{op}"

    async def initiate(self, phone: str) -> str | None:
        token = await self._token(_SCOPE_INITIATE)
        resp = await self._post(
            "initiate",
            self._path("initiate"),
            json={"identifier": phone, "method": "sms", "purpose": "login", "ttl": OTP_TTL_SECONDS},
            headers={"Authorization": f"Bearer {token}"},
            track=True,
        )
        result = _result(resp, "initiate")
        trace = result.get("traceId")
        if not isinstance(trace, str) or not trace:
            raise OtpProviderError("finnotech initiate response malformed")
        return trace

    async def verify(self, challenge: OtpChallenge, code: str) -> bool:
        if not challenge.trace_id:
            return False
        token = await self._token(_SCOPE_VERIFY)
        resp = await self._post(
            "verify",
            self._path("verify"),
            json={"traceId": challenge.trace_id, "otp": code},
            headers={"Authorization": f"Bearer {token}"},
            track=True,
        )
        if 400 <= resp.status_code < 500:
            return False  # wrong or expired code: invalid, not an outage
        result = _result(resp, "verify")
        return result.get("status") == "verified"


def _result(resp: httpx.Response, step: str) -> dict[str, Any]:
    if resp.status_code != 200:
        raise OtpProviderError(f"finnotech {step} failed (HTTP {resp.status_code})")
    try:
        body = resp.json()
        if body.get("status") not in ("DONE", "IN_PROGRESS"):
            raise OtpProviderError(f"finnotech {step} failed (status not DONE)")
        result = body["result"]
        if not isinstance(result, dict):
            raise TypeError
    except OtpProviderError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError):
        raise OtpProviderError(f"finnotech {step} response malformed") from None
    return result


def build_otp_provider(settings: Settings) -> OtpProvider:
    if settings.effective_otp_provider == "fake":
        return FakeOtpProvider(settings)  # raises in production
    return FinnotechOtpProvider(settings)
