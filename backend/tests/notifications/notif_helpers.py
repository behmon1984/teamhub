from __future__ import annotations

import json
from typing import Any

import httpx
from tenancy_helpers import A1, A2, A3, B1
from wi_helpers import WiWorld

from app.notifications import runtime

__all__ = ["Resend", "A1", "A2", "A3", "B1", "notes", "types_of", "uid", "set_email", "settle"]


class Resend:
    """Records the requests the mocked Resend API receives."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json={"id": "email_1"})

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


async def settle() -> None:
    """Wait for the background fan-out of the last request."""
    await runtime.drain()


def uid(ww: WiWorld, phone: str) -> str:
    return str(ww.w.user_ids[phone])


async def notes(ww: WiWorld, who: dict[str, str], **params: Any) -> list[dict[str, Any]]:
    await settle()
    r = await ww.call("GET", "/v1/notifications", who, params=params)
    assert r.status_code == 200, r.text
    items: list[dict[str, Any]] = r.json()["items"]
    return items


def types_of(items: list[dict[str, Any]]) -> list[str]:
    return sorted(i["type"] for i in items)


async def set_email(ww: WiWorld, phone: str, email: str | None) -> None:
    await ww.sql("UPDATE users SET email = :e WHERE id = :i", e=email, i=uid(ww, phone))
