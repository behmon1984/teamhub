from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import httpx
from wi_helpers import WiWorld

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


@dataclass
class Result:
    is_error: bool
    data: Any  # parsed JSON of the tool result text
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def code(self) -> str | None:
        if isinstance(self.data, dict) and isinstance(self.data.get("error"), dict):
            code: str = self.data["error"]["code"]
            return code
        return None


@dataclass
class McpWorld:
    ww: WiWorld
    _id: int = 0

    @property
    def w(self) -> Any:
        return self.ww.w

    @property
    def client(self) -> httpx.AsyncClient:
        return self.ww.client

    def uid(self, phone: str) -> str:
        return str(self.w.user_ids[phone])

    async def make_token(self, who: dict[str, str], name: str = "t", **body: Any) -> dict[str, Any]:
        r = await self.w.call("POST", "/v1/me/mcp-tokens", who, json={"name": name, **body})
        assert r.status_code == 201, r.text
        out: dict[str, Any] = r.json()
        return out

    async def token_for(self, who: dict[str, str]) -> str:
        return str((await self.make_token(who))["token"])

    async def rpc(
        self,
        token: str | None,
        method: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        self._id += 1
        h = dict(MCP_HEADERS)
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        h.update(headers or {})
        body = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}}
        return await self.client.post("/mcp", headers=h, json=body)

    async def call(self, token: str, tool: str, **args: Any) -> Result:
        r = await self.rpc(token, "tools/call", {"name": tool, "arguments": args})
        assert r.status_code == 200, r.text
        body = r.json()
        assert "result" in body, body
        res = body["result"]
        text = res["content"][0]["text"]
        return Result(bool(res.get("isError")), json.loads(text), body)

    async def sql(self, query: str, **params: Any) -> list[Any]:
        return await self.ww.sql(query, **params)
