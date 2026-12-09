"""FastAPI's generated routes for tag ``notes-todos`` must match docs/openapi.yaml."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from app.config import Settings
from app.main import create_app

SPEC = Path(__file__).resolve().parents[3] / "docs" / "openapi.yaml"
METHODS = {"get", "post", "patch", "put", "delete"}
EXPECTED = {
    "listNotes",
    "createNote",
    "getNote",
    "updateNote",
    "deleteNote",
    "noteToWorkItem",
    "listTodos",
    "createTodo",
    "updateTodo",
    "deleteTodo",
}


def _ops(doc: dict[str, Any]) -> dict[str, tuple[str, str, int]]:
    out: dict[str, tuple[str, str, int]] = {}
    for path, item in doc["paths"].items():
        for method, op in item.items():
            if method in METHODS and "notes-todos" in op.get("tags", []):
                ok = min(int(c) for c in op["responses"] if c.startswith("2"))
                out[op["operationId"]] = (method, path, ok)
    return out


def _generated() -> dict[str, Any]:
    return create_app(Settings(env="development", otp_provider="fake")).openapi()  # type: ignore[call-arg]


def test_generated_routes_match_spec() -> None:
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    want, got = _ops(spec), _ops(_generated())
    assert set(want) == EXPECTED
    assert got == want


def test_request_bodies_and_query_params_use_spec_fields() -> None:
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    generated = _generated()
    for name in ("NoteWrite", "NoteToWorkItem", "TodoWrite"):
        want = spec["components"]["schemas"][name]
        got = generated["components"]["schemas"][name]
        assert set(got["properties"]) == set(want["properties"]), name
        assert set(got.get("required", [])) == set(want.get("required", [])), name
        assert got.get("additionalProperties") is False, name
    for name in ("NoteOut", "TodoOut"):
        spec_name = name.removesuffix("Out")
        want = spec["components"]["schemas"][spec_name]
        got = generated["components"]["schemas"][name]
        assert set(want["required"]) <= set(got["properties"]), name
        assert set(got["properties"]) <= set(want["properties"]), name
    params = {p["name"] for p in generated["paths"]["/v1/todos"]["get"]["parameters"]}
    assert {"week_of", "date", "cursor", "limit"} <= params
    body = generated["paths"]["/v1/notes/{note_id}/to-work-item"]["post"]
    assert body["operationId"] == "noteToWorkItem"
