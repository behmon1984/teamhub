"""Pure unit tests (no DB): encryption, pacing gate, effective assignee."""

from __future__ import annotations

import base64
import os
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.crypto import CryptoError, SecretBox, secret_box
from app.plane_sync.pacing import PacedTransport, RateGate
from app.plane_sync.service import effective_assignee


def _key() -> SecretStr:
    return SecretStr(base64.urlsafe_b64encode(os.urandom(32)).decode())


def test_roundtrip_and_aad_binding() -> None:
    box = SecretBox(_key())
    blob = box.encrypt("plane_api_secret", b"ctx")
    assert b"plane_api_secret" not in blob
    assert box.decrypt(blob, b"ctx") == b"plane_api_secret"
    with pytest.raises(CryptoError):
        box.decrypt(blob, b"other-row")


def test_wrong_key_fails_without_leaking() -> None:
    blob = SecretBox(_key()).encrypt("topsecret")
    with pytest.raises(CryptoError) as exc:
        SecretBox(_key()).decrypt(blob)
    assert "topsecret" not in str(exc.value)


def test_nonce_is_unique_per_encryption() -> None:
    box = SecretBox(_key())
    blobs = {box.encrypt("same") for _ in range(200)}
    assert len(blobs) == 200
    assert len({b[1:13] for b in blobs}) == 200  # nonces differ


def test_tamper_and_malformed_rejected() -> None:
    box = SecretBox(_key())
    blob = bytearray(box.encrypt("x"))
    blob[-1] ^= 1
    with pytest.raises(CryptoError):
        box.decrypt(bytes(blob))
    with pytest.raises(CryptoError):
        box.decrypt(b"short")


def test_master_key_validation_and_repr() -> None:
    with pytest.raises(CryptoError):
        SecretBox(SecretStr(base64.urlsafe_b64encode(b"too-short").decode()))
    with pytest.raises(CryptoError):
        SecretBox(SecretStr("!!!not base64!!!"))
    key = _key()
    assert key.get_secret_value() not in repr(SecretBox(key))
    with pytest.raises(CryptoError):
        secret_box(Settings(env="development"))  # type: ignore[call-arg]


async def test_rate_gate_waits_for_window() -> None:
    now = [0.0]
    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)
        now[0] += s

    gate = RateGate(3, 60.0, clock=lambda: now[0], sleep=sleep)
    for _ in range(3):
        await gate.acquire()
    assert slept == []
    await gate.acquire()  # 4th inside the window waits until the first one expires
    assert slept == [60.0]


async def test_paced_transport_passes_through() -> None:
    calls: list[int] = []

    async def acquire() -> None:
        calls.append(1)

    gate = RateGate(10)
    gate.acquire = acquire  # type: ignore[method-assign]
    inner = httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    async with httpx.AsyncClient(transport=PacedTransport(inner, gate), base_url="http://x") as c:
        assert (await c.get("/a")).status_code == 200
    assert calls == [1]


def test_effective_assignee_rules() -> None:
    u1, u2 = uuid4(), uuid4()
    none = effective_assignee(None, {})
    assert (none.user_id, none.plane_member_id, none.source) == (None, None, "none")
    # TeamHub owns the assignee; unmapped -> represented only by the member label
    unmapped = effective_assignee(u1, {u1: None})
    assert (unmapped.user_id, unmapped.plane_member_id, unmapped.source) == (u1, None, "teamhub")
    # once mapped the real Plane assignee is used
    mapped = effective_assignee(u1, {u1: "pm-1"})
    assert (mapped.user_id, mapped.plane_member_id, mapped.source) == (u1, "pm-1", "plane")
    # no TeamHub assignee: adopt a Plane assignee that maps back to a user
    adopted = effective_assignee(None, {u2: "pm-2"}, plane_assignee_ids=["x", "pm-2"])
    assert (adopted.user_id, adopted.source) == (u2, "plane")
    # TeamHub assignee wins over a different Plane assignee
    assert effective_assignee(u1, {u1: None, u2: "pm-2"}, plane_assignee_ids=["pm-2"]).user_id == u1
