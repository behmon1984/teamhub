"""Token gate, tool list and transport basics for /mcp."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from mcp_helpers import McpWorld

SPEC = Path(__file__).resolve().parents[3] / "docs" / "openapi.yaml"
INIT = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "pytest", "version": "1"},
}


def _x_mcp() -> dict[str, Any]:
    doc = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    out: dict[str, Any] = doc["x-mcp"]
    return out


async def test_initialize_and_tools_list_match_spec(mw: McpWorld) -> None:
    token = await mw.token_for(mw.w.a1)
    r = await mw.rpc(token, "initialize", INIT)
    assert r.status_code == 200
    assert r.json()["result"]["serverInfo"]["name"] == "teamhub"
    r = await mw.rpc(token, "tools/list")
    tools = {t["name"]: t for t in r.json()["result"]["tools"]}
    spec = _x_mcp()
    assert set(tools) == set(spec["tools"]) and len(tools) == 10
    for name, tool in tools.items():
        ann = tool["annotations"]
        assert ann["readOnlyHint"] is (name not in spec["write_tools"]), name
        assert ann["destructiveHint"] is False, name
        assert tool["inputSchema"]["type"] == "object", name


async def test_mcp_path_with_trailing_slash(mw: McpWorld) -> None:
    token = await mw.token_for(mw.w.a1)
    r = await mw.client.post(
        "/mcp/",
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert r.status_code == 200
    assert len(r.json()["result"]["tools"]) == 10


async def test_unauthenticated_variants_all_401_same_body(mw: McpWorld) -> None:
    good = await mw.make_token(mw.w.a1, "gone")
    revoked = good["token"]
    r = await mw.w.call("DELETE", f"/v1/me/mcp-tokens/{good['id']}", mw.w.a1)
    assert r.status_code == 204
    expired = await mw.make_token(mw.w.a1, "old")
    await mw.sql(
        "UPDATE mcp_tokens SET expires_at = now() - interval '1 hour' WHERE id = :i",
        i=expired["id"],
    )
    jwt = mw.w.a1["Authorization"].removeprefix("Bearer ")
    bodies = []
    for tok in (None, "thub_mcp_unknown", revoked, expired["token"], jwt, "garbage"):
        r = await mw.rpc(tok, "tools/list")
        assert r.status_code == 401, tok
        assert r.headers["www-authenticate"] == "Bearer"
        bodies.append(r.json())
    assert all(b == bodies[0] for b in bodies)


async def test_mcp_token_is_not_a_v1_credential(mw: McpWorld) -> None:
    token = await mw.token_for(mw.w.a1)
    r = await mw.client.get("/v1/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


async def test_last_used_updates_at_most_once_a_minute(mw: McpWorld) -> None:
    created = await mw.make_token(mw.w.a1)
    token = created["token"]
    assert created["last_used_at"] is None if "last_used_at" in created else True
    await mw.rpc(token, "tools/list")
    (first,) = await mw.sql("SELECT last_used_at FROM mcp_tokens WHERE id = :i", i=created["id"])
    assert first[0] is not None
    await mw.rpc(token, "tools/list")
    (second,) = await mw.sql("SELECT last_used_at FROM mcp_tokens WHERE id = :i", i=created["id"])
    assert second[0] == first[0]
