"""/v1/me/mcp-tokens behaviour and spec match."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from mcp_helpers import McpWorld

from app.config import Settings
from app.main import create_app

SPEC = Path(__file__).resolve().parents[3] / "docs" / "openapi.yaml"
OPS = {
    "listMcpTokens": ("get", "/v1/me/mcp-tokens", 200),
    "createMcpToken": ("post", "/v1/me/mcp-tokens", 201),
    "revokeMcpToken": ("delete", "/v1/me/mcp-tokens/{token_id}", 204),
}


def _ops(doc: dict[str, Any]) -> dict[str, tuple[str, str, int]]:
    out: dict[str, tuple[str, str, int]] = {}
    for path, item in doc["paths"].items():
        for method, op in item.items():
            if method in {"get", "post", "delete"} and "mcp-tokens" in op.get("tags", []):
                ok = min(int(c) for c in op["responses"] if c.startswith("2"))
                out[op["operationId"]] = (method, path, ok)
    return out


def test_generated_routes_match_spec() -> None:
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    generated = create_app(Settings(env="development", otp_provider="fake")).openapi()  # type: ignore[call-arg]
    assert _ops(spec) == OPS
    assert _ops(generated) == OPS
    want = spec["components"]["schemas"]["McpTokenCreate"]
    got = generated["components"]["schemas"]["McpTokenCreate"]
    assert set(got["properties"]) == set(want["properties"])
    assert set(got.get("required", [])) == set(want["required"])
    assert got.get("additionalProperties") is False
    token = spec["components"]["schemas"]["McpToken"]
    out = generated["components"]["schemas"]["McpTokenOut"]
    assert set(token["required"]) <= set(out["properties"]) <= set(token["properties"])
    created = generated["components"]["schemas"]["McpTokenCreated"]
    assert "token" in created["properties"]


async def test_plaintext_shown_once_and_only_hash_stored(mw: McpWorld) -> None:
    created = await mw.make_token(mw.w.a1, "claude")
    token = created["token"]
    assert token.startswith("thub_mcp_") and created["prefix"] == token[:17]
    r = await mw.w.call("GET", "/v1/me/mcp-tokens", mw.w.a1)
    assert r.status_code == 200
    body = r.json()
    assert [i["id"] for i in body["items"]] == [created["id"]]
    assert "token" not in body["items"][0] and token not in r.text
    (row,) = await mw.sql("SELECT token_hash, prefix FROM mcp_tokens")
    assert bytes(row[0]) != token.encode() and token.encode() not in bytes(row[0])
    assert row[1] == token[:17]


async def test_validation_and_active_limit(mw: McpWorld) -> None:
    bad = await mw.w.call("POST", "/v1/me/mcp-tokens", mw.w.a1, json={"name": "x" * 81})
    assert bad.status_code == 422
    past = await mw.w.call(
        "POST",
        "/v1/me/mcp-tokens",
        mw.w.a1,
        json={"name": "p", "expires_at": "2020-01-01T00:00:00Z"},
    )
    assert past.status_code == 422
    extra = await mw.w.call("POST", "/v1/me/mcp-tokens", mw.w.a1, json={"name": "p", "x": 1})
    assert extra.status_code == 422
    first = await mw.make_token(mw.w.a1, "t0", expires_at="2099-01-01T00:00:00Z")
    assert first["expires_at"].startswith("2099-01-01")
    for i in range(1, 10):
        await mw.make_token(mw.w.a1, f"t{i}")
    r = await mw.w.call("POST", "/v1/me/mcp-tokens", mw.w.a1, json={"name": "eleventh"})
    assert r.status_code == 409 and r.json()["code"] == "conflict"
    # another user is unaffected; revoking frees a slot
    await mw.make_token(mw.w.a2)
    r = await mw.w.call("DELETE", f"/v1/me/mcp-tokens/{first['id']}", mw.w.a1)
    assert r.status_code == 204
    await mw.make_token(mw.w.a1, "again")


async def test_revoke_own_only(mw: McpWorld) -> None:
    mine = await mw.make_token(mw.w.a1)
    theirs = await mw.make_token(mw.w.a2)
    other = await mw.w.call("DELETE", f"/v1/me/mcp-tokens/{theirs['id']}", mw.w.a1)
    missing = await mw.w.call(
        "DELETE", "/v1/me/mcp-tokens/00000000-0000-4000-8000-000000000000", mw.w.a1
    )
    assert other.status_code == missing.status_code == 404
    a, b = other.json(), missing.json()
    a.pop("request_id"), b.pop("request_id")
    assert a == b
    # a2's token still works
    r = await mw.rpc(theirs["token"], "tools/list")
    assert r.status_code == 200
    r = await mw.w.call("DELETE", f"/v1/me/mcp-tokens/{mine['id']}", mw.w.a1)
    assert r.status_code == 204
    r = await mw.rpc(mine["token"], "tools/list")
    assert r.status_code == 401
    r = await mw.w.call("GET", "/v1/me/mcp-tokens", mw.w.a1)
    assert r.json()["items"] == []
    unauth = await mw.client.get("/v1/me/mcp-tokens")
    assert unauth.status_code == 401
