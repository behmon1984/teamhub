"""MCP token endpoints, /mcp authentication and the JWT / MCP-token separation."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import yaml
from mcp_helpers import McpWorld

from app.config import Settings
from app.main import create_app

SPEC = Path(__file__).resolve().parents[3] / "docs" / "openapi.yaml"
EXPECTED_OPS = {"listMcpTokens", "createMcpToken", "revokeMcpToken"}


def _ops(doc: dict[str, Any]) -> dict[str, tuple[str, str, int]]:
    out: dict[str, tuple[str, str, int]] = {}
    for path, item in doc["paths"].items():
        for method, op in item.items():
            if method in {"get", "post", "delete"} and "mcp-tokens" in op.get("tags", []):
                ok = min(int(c) for c in op["responses"] if c.startswith("2"))
                out[op["operationId"]] = (method, path, ok)
    return out


def test_token_routes_match_spec() -> None:
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    generated = create_app(Settings(env="development", otp_provider="fake")).openapi()  # type: ignore[call-arg]
    want, got = _ops(spec), _ops(generated)
    assert set(want) == EXPECTED_OPS
    assert got == want
    schemas = generated["components"]["schemas"]
    spec_token = set(spec["components"]["schemas"]["McpToken"]["properties"])
    assert set(schemas["McpTokenOut"]["properties"]) == spec_token
    assert set(schemas["McpTokenCreated"]["properties"]) == spec_token | {"token"}
    want_create = spec["components"]["schemas"]["McpTokenCreate"]
    got_create = generated["components"]["schemas"]["McpTokenCreate"]
    assert set(got_create["properties"]) == set(want_create["properties"])
    assert got_create.get("additionalProperties") is False


async def test_create_list_revoke_and_plaintext_once(mw: McpWorld) -> None:
    created = await mw.make_token(mw.w.a1, "claude-desktop")
    token = created["token"]
    assert token.startswith("thub_mcp_") and created["prefix"] == token[:17]
    assert created["last_used_at"] is None
    r = await mw.w.call("GET", "/v1/me/mcp-tokens", mw.w.a1)
    assert r.status_code == 200
    items = r.json()["items"]
    assert [i["id"] for i in items] == [created["id"]]
    assert "token" not in items[0] and token not in r.text
    # only the hash is stored
    (row,) = await mw.sql("SELECT token_hash, prefix FROM mcp_tokens")
    assert bytes(row[0]) != token.encode() and token.encode() not in bytes(row[0])
    assert row[1] == token[:17]

    r = await mw.w.call("DELETE", f"/v1/me/mcp-tokens/{created['id']}", mw.w.a1)
    assert r.status_code == 204
    assert (await mw.w.call("GET", "/v1/me/mcp-tokens", mw.w.a1)).json()["items"] == []
    assert (await mw.rpc(token, "tools/list")).status_code == 401


async def test_revoke_other_users_token_is_404_same_as_unknown(mw: McpWorld) -> None:
    mine = await mw.make_token(mw.w.a1)
    other = await mw.w.call("DELETE", f"/v1/me/mcp-tokens/{mine['id']}", mw.w.a2)
    unknown = await mw.w.call("DELETE", f"/v1/me/mcp-tokens/{uuid.uuid4()}", mw.w.a2)
    assert other.status_code == unknown.status_code == 404
    strip = lambda r: {k: v for k, v in r.json().items() if k != "request_id"}  # noqa: E731
    assert strip(other) == strip(unknown)
    # still usable by its owner
    assert (await mw.rpc(mine["token"], "tools/list")).status_code == 200


async def test_max_ten_active_tokens(mw: McpWorld) -> None:
    for i in range(10):
        await mw.make_token(mw.w.a1, f"t{i}")
    r = await mw.w.call("POST", "/v1/me/mcp-tokens", mw.w.a1, json={"name": "eleven"})
    assert r.status_code == 409 and r.json()["code"] == "conflict"
    # another user is unaffected
    await mw.make_token(mw.w.a2)


async def test_create_validation(mw: McpWorld) -> None:
    r = await mw.w.call(
        "POST",
        "/v1/me/mcp-tokens",
        mw.w.a1,
        json={"name": "x", "expires_at": "2020-01-01T00:00:00Z"},
    )
    assert r.status_code == 422
    r = await mw.w.call("POST", "/v1/me/mcp-tokens", mw.w.a1, json={"name": "x", "extra": 1})
    assert r.status_code == 422
    r = await mw.w.call("POST", "/v1/me/mcp-tokens", None, json={"name": "x"})
    assert r.status_code == 401


async def test_unauthenticated_requests_are_401_without_detail(mw: McpWorld) -> None:
    good = await mw.token_for(mw.w.a1)
    revoked = await mw.make_token(mw.w.a1, "r")
    await mw.w.call("DELETE", f"/v1/me/mcp-tokens/{revoked['id']}", mw.w.a1)
    expired = await mw.make_token(mw.w.a1, "e")
    await mw.sql(
        "UPDATE mcp_tokens SET expires_at = now() - interval '1 minute' WHERE id = :i",
        i=expired["id"],
    )
    jwt = mw.w.a1["Authorization"].removeprefix("Bearer ")
    bodies = []
    for tok in (None, "thub_mcp_unknown", revoked["token"], expired["token"], jwt, "x"):
        r = await mw.rpc(tok, "tools/list")
        assert r.status_code == 401, tok
        assert r.headers["www-authenticate"] == "Bearer"
        bodies.append(r.text)
    assert len(set(bodies)) == 1
    assert (await mw.rpc(good, "tools/list")).status_code == 200


async def test_mcp_token_does_not_work_on_v1(mw: McpWorld) -> None:
    token = await mw.token_for(mw.w.a1)
    r = await mw.client.get("/v1/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401
    r = await mw.client.get("/v1/me/mcp-tokens", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


async def test_last_used_updates_at_most_once_a_minute(mw: McpWorld) -> None:
    created = await mw.make_token(mw.w.a1)
    token = created["token"]
    await mw.rpc(token, "tools/list")
    first = (await mw.w.call("GET", "/v1/me/mcp-tokens", mw.w.a1)).json()["items"][0][
        "last_used_at"
    ]
    assert first is not None
    await mw.rpc(token, "tools/list")
    second = (await mw.w.call("GET", "/v1/me/mcp-tokens", mw.w.a1)).json()["items"][0][
        "last_used_at"
    ]
    assert second == first


async def test_deactivated_user_token_is_rejected(mw: McpWorld) -> None:
    token = await mw.token_for(mw.w.a2)
    await mw.sql("UPDATE users SET is_active = false WHERE id = :i", i=mw.uid("09121000002"))
    assert (await mw.rpc(token, "tools/list")).status_code == 401
