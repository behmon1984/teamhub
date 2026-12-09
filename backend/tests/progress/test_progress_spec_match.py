"""FastAPI's generated routes/schemas for progress, events and digest must match the spec."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from app.config import Settings
from app.main import create_app

SPEC = Path(__file__).resolve().parents[3] / "docs" / "openapi.yaml"
METHODS = {"get", "post", "patch", "put", "delete"}
EXPECTED = {"getProjectProgress", "getSpaceProgress", "listEvents", "getDigest"}
TAGS = {"progress", "events", "digest"}
SCHEMAS = {
    "ProjectProgress": None,
    "SpaceProgress": None,
    "ProgressItem": None,
    "CycleProgress": None,
    "KpiCounts": None,
    "Digest": None,
    "Event": None,
}


def _ops(doc: dict[str, Any]) -> dict[str, tuple[str, str, int]]:
    out: dict[str, tuple[str, str, int]] = {}
    for path, item in doc["paths"].items():
        for method, op in item.items():
            if method in METHODS and TAGS & set(op.get("tags", [])):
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


def test_query_parameters_match_spec() -> None:
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    generated = _generated()
    for path, op in (
        ("/v1/spaces/{space_id}/events", "get"),
        ("/v1/spaces/{space_id}/digest", "get"),
    ):
        want = {p["name"] for p in spec["paths"][path][op]["parameters"] if "name" in p}
        want |= {
            spec["components"]["parameters"][p["$ref"].rsplit("/", 1)[1]]["name"]
            for p in spec["paths"][path][op]["parameters"]
            if "$ref" in p
        }
        got = {p["name"] for p in generated["paths"][path][op]["parameters"] if p["in"] == "query"}
        assert got == want - {"space_id"}, path


def test_response_schemas_use_spec_fields() -> None:
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    generated = _generated()
    for name in ("ProjectProgress", "SpaceProgress", "ProgressItem", "CycleProgress", "KpiCounts"):
        want = spec["components"]["schemas"][name]
        got = generated["components"]["schemas"][name]
        assert set(got["properties"]) == set(want["properties"]), name
        assert set(want.get("required", [])) <= set(got.get("required", [])), name
    # events: item fields and the page envelope
    event = generated["components"]["schemas"]["EventOut"]
    assert set(event["properties"]) == set(spec["components"]["schemas"]["Event"]["properties"])
    page = generated["components"]["schemas"]["EventPage"]
    assert set(page["properties"]) == {"items", "next_cursor"}
    # digest: top level and per-project entry
    digest = generated["components"]["schemas"]["Digest"]
    assert set(digest["properties"]) == set(spec["components"]["schemas"]["Digest"]["properties"])
    entry_want = spec["components"]["schemas"]["Digest"]["properties"]["projects"]["items"]
    entry = generated["components"]["schemas"]["DigestProject"]
    assert set(entry["properties"]) == set(entry_want["properties"])
