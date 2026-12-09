from __future__ import annotations

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth.otp import FakeOtpProvider

PHONE = "09123456789"
PHONE2 = "09351112233"


async def make_user(db_url: str, phone: str = PHONE, **cols: object) -> None:
    values: dict[str, object] = {"phone": phone, "name": "Test User", "super": False}
    values.update(cols)
    engine = create_async_engine(db_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO users (phone, name, is_superadmin, is_active) "
                    "VALUES (:phone, :name, :super, COALESCE(:active, true))"
                ),
                {"active": None, **values},
            )
    finally:
        await engine.dispose()


def provider(client: httpx.AsyncClient) -> FakeOtpProvider:
    p = client.app.state.otp_provider  # type: ignore[attr-defined]
    assert isinstance(p, FakeOtpProvider)
    return p


async def login(
    client: httpx.AsyncClient, phone: str = PHONE, device: str | None = None
) -> dict[str, object]:
    r = await client.post("/v1/auth/otp/send", json={"phone": phone})
    assert r.status_code == 202
    body: dict[str, object] = {"phone": phone, "code": provider(client).codes[phone]}
    if device:
        body["device_name"] = device
    r = await client.post("/v1/auth/otp/verify", json=body)
    assert r.status_code == 200, r.text
    out: dict[str, object] = r.json()
    return out


def bearer(tokens: dict[str, object]) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}
