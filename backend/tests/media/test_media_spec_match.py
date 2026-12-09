"""FastAPI's generated routes for tags media/voice/stt-worker must match docs/openapi.yaml."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from app.config import Settings
from app.main import create_app

SPEC = Path(__file__).resolve().parents[3] / "docs" / "openapi.yaml"
TAGS = {"media", "voice", "stt-worker"}
METHODS = {"get", "post", "patch", "put", "delete"}
EXPECTED = {
    "uploadAttachment",
    "getAttachment",
    "uploadVoice",
    "getVoice",
    "retryVoice",
    "claimSttJob",
    "submitSttResult",
}


def _ops(doc: dict[str, Any]) -> dict[str, tuple[str, str, int]]:
    out: dict[str, tuple[str, str, int]] = {}
    for path, item in doc["paths"].items():
        for method, op in item.items():
            if method in METHODS and TAGS & set(op.get("tags", [])):
                ok = [int(c) for c in op["responses"] if c.startswith("2")]
                out[op["operationId"]] = (method, path, min(ok))
    return out


def _generated() -> dict[str, Any]:
    return create_app(Settings(env="development", otp_provider="fake")).openapi()  # type: ignore[call-arg]


def test_generated_routes_match_spec() -> None:
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    spec_ops, gen_ops = _ops(spec), _ops(_generated())
    assert set(spec_ops) == EXPECTED
    assert gen_ops == spec_ops


def test_internal_ops_are_marked_x_internal() -> None:
    gen = _generated()
    for path in ("/v1/internal/stt/jobs/claim", "/v1/internal/stt/jobs/{job_id}/result"):
        assert gen["paths"][path]["post"]["x-internal"] is True


def test_result_body_and_response_fields_follow_spec() -> None:
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))["components"]["schemas"]
    gen = _generated()["components"]["schemas"]
    assert set(gen["SttResult"]["properties"]) == set(spec["SttResult"]["properties"])
    assert set(gen["SttJob"]["properties"]) == set(spec["SttJob"]["properties"])
    assert set(gen["AttachmentUrl"]["properties"]) == set(spec["AttachmentUrl"]["properties"])
    assert set(gen["AttachmentOut"]["properties"]) == set(spec["Attachment"]["properties"])
    assert set(gen["VoiceNoteOut"]["properties"]) == set(spec["VoiceNote"]["properties"])
    assert set(gen["SttResult"]["required"]) == set(spec["SttResult"]["required"])
    assert "deadline_at" in spec["SttJob"]["required"]
    assert "deadline_at" in gen["SttJob"]["properties"]


def test_signed_media_route_is_not_part_of_the_public_contract() -> None:
    assert not any(p.startswith("/v1/media/") for p in _generated()["paths"])
