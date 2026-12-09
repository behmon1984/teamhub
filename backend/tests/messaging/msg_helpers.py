from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx
from tenancy_helpers import World


@dataclass
class MsgWorld:
    w: World
    gen_a: str  # general channel, space A
    proj_a_ch: str  # channel of the open project A
    hidden_ch: str  # channel of hidden project (only a1 is a member)
    gen_b: str
    proj_b_ch: str

    async def post(
        self, who: dict[str, str], channel: str, body: str = "hi", **extra: Any
    ) -> httpx.Response:
        return await self.w.call(
            "POST", f"/v1/channels/{channel}/messages", who, json={"body": body, **extra}
        )

    async def post_ok(
        self, who: dict[str, str], channel: str, body: str = "hi", **extra: Any
    ) -> dict[str, Any]:
        r = await self.post(who, channel, body, **extra)
        assert r.status_code == 201, r.text
        out: dict[str, Any] = r.json()
        return out
