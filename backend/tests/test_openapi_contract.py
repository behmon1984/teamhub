"""Structural checks on the v1 API contract (docs/openapi.yaml)."""

import ast
from pathlib import Path
from typing import Any

import pytest
import yaml
from openapi_spec_validator import validate

SPEC_PATH = Path(__file__).resolve().parents[2] / "docs" / "openapi.yaml"
METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
PUBLIC_V1 = ("/v1/auth/otp/", "/v1/auth/refresh", "/v1/auth/methods")


@pytest.fixture(scope="module")
def spec() -> dict[str, Any]:
    loaded = yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _operations(spec: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (path, method, op)
        for path, item in spec["paths"].items()
        for method, op in item.items()
        if method in METHODS
    ]


def _resolve(spec: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    ref = node.get("$ref")
    if ref is None:
        return node
    target: Any = spec
    for part in ref.removeprefix("#/").split("/"):
        target = target[part]
    assert isinstance(target, dict)
    return target


def test_spec_is_valid_openapi_31(spec: dict[str, Any]) -> None:
    assert spec["openapi"].startswith("3.1")
    validate(spec)


def test_server_url(spec: dict[str, Any]) -> None:
    assert spec["servers"][0]["url"] == "https://teamhub.example.com"


def test_v1_paths_require_bearer(spec: dict[str, Any]) -> None:
    default_security = spec.get("security", [])
    checked = 0
    for path, method, op in _operations(spec):
        if not path.startswith("/v1/"):
            continue
        if path.startswith(PUBLIC_V1) or path.startswith("/v1/internal/"):
            continue
        security = op.get("security", default_security)
        assert any("bearerAuth" in req for req in security), f"{method} {path} lacks bearerAuth"
        checked += 1
    assert checked > 40


def test_internal_paths_use_worker_token(spec: dict[str, Any]) -> None:
    internal = [(p, m, o) for p, m, o in _operations(spec) if p.startswith("/v1/internal/")]
    assert internal
    for path, method, op in internal:
        assert op.get("x-internal") is True, f"{method} {path}"
        assert op["security"] == [{"workerToken": []}]


def test_every_operation_has_unique_id(spec: dict[str, Any]) -> None:
    ids = [op.get("operationId") for _, _, op in _operations(spec)]
    assert all(ids)
    assert len(ids) == len(set(ids))


def test_every_operation_has_problem_4xx(spec: dict[str, Any]) -> None:
    for path, method, op in _operations(spec):
        found = False
        for status, resp in op["responses"].items():
            if not status.startswith("4"):
                continue
            content = _resolve(spec, resp).get("content", {})
            schema = content.get("application/problem+json", {}).get("schema", {})
            if schema.get("$ref") == "#/components/schemas/Problem":
                found = True
        assert found, f"{method} {path} has no 4xx Problem response"


def test_lists_are_cursor_paginated(spec: dict[str, Any]) -> None:
    for path, method, op in _operations(spec):
        ok = _resolve(spec, op["responses"].get("200", {}))
        schema = ok.get("content", {}).get("application/json", {}).get("schema", {})
        if "next_cursor" in schema.get("properties", {}):
            refs = [p["$ref"] for p in op["parameters"] if "$ref" in p]
            assert "#/components/parameters/Cursor" in refs, f"{method} {path}"
            assert "#/components/parameters/Limit" in refs, f"{method} {path}"


def test_problem_codes_listed(spec: dict[str, Any]) -> None:
    codes = set(spec["components"]["schemas"]["ErrorCode"]["enum"])
    required = {
        "otp_rate_limited",
        "otp_invalid",
        "not_found",
        "validation_error",
        "forbidden_role",
        "plane_unavailable",
        "payload_too_large",
        "unsupported_media_type",
    }
    assert required <= codes


def test_every_error_code_in_the_source_is_listed(spec: dict[str, Any]) -> None:
    # callable -> position of its ``code`` argument; ``__init__`` covers ApiError subclasses.
    raisers = {"ApiError": 1, "MediaError": 1, "problem": 1, "__init__": 1, "_unauthorized": 0}
    # chosen by a dict lookup in app/api/errors.py, so not visible as an argument
    found = {"not_found", "method_not_allowed", "http_error"}
    for source in (Path(__file__).resolve().parents[1] / "app").rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            position = raisers.get(str(name))
            if position is None or len(node.args) <= position:
                continue
            code = node.args[position]
            if isinstance(code, ast.Constant) and isinstance(code.value, str):
                found.add(code.value)
    assert {"otp_attempts_exceeded", "email_change_not_allowed", "empty_file"} <= found
    missing = found - set(spec["components"]["schemas"]["ErrorCode"]["enum"])
    assert not missing, f"codes missing from ErrorCode: {sorted(missing)}"


def test_websocket_documented(spec: dict[str, Any]) -> None:
    ws = spec["x-websocket"]
    assert {"message.created", "voice.updated", "notification.created"} <= set(
        ws["server_to_client"]
    )
