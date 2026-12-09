"""FastAPI's generated routes for tag ``messaging`` must match docs/openapi.yaml."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from app.config import Settings
from app.main import create_app

SPEC = Path(__file__).resolve().parents[3] / "docs" / "openapi.yaml"
METHODS = {"get", "post", "patch", "put", "delete"}
EXPECTED = {
    "listChannels",
    "listMessages",
    "postMessage",
    "markChannelRead",
    "editMessage",
    "deleteMessage",
    "getUnreadCounts",
}


def _ops(doc: dict[str, Any], tag: str) -> dict[str, tuple[str, str, int]]:
    out: dict[str, tuple[str, str, int]] = {}
    for path, item in doc["paths"].items():
        for method, op in item.items():
            if method in METHODS and (
                tag in op.get("tags", []) or op["operationId"] == "getUnreadCounts"
            ):
                ok = min(int(c) for c in op["responses"] if c.startswith("2"))
                out[op["operationId"]] = (method, path, ok)
    return out


def test_generated_routes_match_spec() -> None:
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    generated = create_app(Settings(env="development", otp_provider="fake")).openapi()  # type: ignore[call-arg]
    want, got = _ops(spec, "messaging"), _ops(generated, "messaging")
    assert set(want) == EXPECTED
    assert got == want


def test_request_bodies_use_spec_fields() -> None:
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    generated = create_app(Settings(env="development", otp_provider="fake")).openapi()  # type: ignore[call-arg]
    for name in ("MessageCreate", "MessageEdit", "ReadMarker"):
        want = spec["components"]["schemas"][name]
        got = generated["components"]["schemas"][name]
        assert set(got["properties"]) == set(want["properties"]), name
        assert set(got.get("required", [])) == set(want.get("required", [])), name
        assert got.get("additionalProperties") is False, name


def test_ws_route_is_outside_v1() -> None:
    app = create_app(Settings(env="development", otp_provider="fake"))  # type: ignore[call-arg]
    paths: set[str | None] = set()
    for r in app.routes:
        paths.add(getattr(r, "path", None))
        inner = getattr(r, "original_router", None)
        paths |= {getattr(x, "path", None) for x in getattr(inner, "routes", [])}
    assert "/ws" in paths
