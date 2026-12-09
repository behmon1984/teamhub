"""FastAPI's generated routes for tags admin/spaces must match docs/openapi.yaml."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from app.config import Settings
from app.main import create_app

SPEC = Path(__file__).resolve().parents[3] / "docs" / "openapi.yaml"
TAGS = {"admin", "spaces", "webhooks"}
METHODS = {"get", "post", "patch", "put", "delete"}


def _ops(doc: dict[str, Any], prefix: str) -> dict[str, tuple[str, str, int]]:
    out: dict[str, tuple[str, str, int]] = {}
    for path, item in doc["paths"].items():
        for method, op in item.items():
            if method in METHODS and TAGS & set(op.get("tags", [])):
                ok = [int(c) for c in op["responses"] if c.startswith("2")]
                out[op["operationId"]] = (method, prefix + path.removeprefix(prefix), min(ok))
    return out


def test_generated_routes_match_spec() -> None:
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    settings = Settings(env="development", otp_provider="fake")  # type: ignore[call-arg]
    generated = create_app(settings).openapi()
    spec_ops = _ops(spec, "")
    gen_ops = _ops(generated, "")
    assert {k: v[:2] for k, v in gen_ops.items()} == {k: v[:2] for k, v in spec_ops.items()}
    # success status codes agree too (e.g. 201 on create, 204 on delete)
    assert {k: v[2] for k, v in gen_ops.items()} == {k: v[2] for k, v in spec_ops.items()}
    # 22 tenancy ops + 5 Plane admin ops (T6) + the Plane webhook receiver
    assert len(spec_ops) == 28
    assert {
        "adminGetPlaneLink",
        "adminCheckPlaneLink",
        "adminListPlaneMembers",
        "adminMapPlaneMember",
        "adminPlaneInvite",
        "receivePlaneWebhook",
    } <= set(gen_ops)


def test_plane_schemas_use_spec_fields() -> None:
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    generated = create_app(Settings(env="development", otp_provider="fake")).openapi()  # type: ignore[call-arg]
    for name in (
        "PlaneLinkStatus",
        "PlaneMember",
        "PlaneMemberMapping",
        "PlaneMembersOverview",
        "PlaneMemberMap",
        "PlaneInviteRequest",
        "PlaneInviteResult",
    ):
        want = spec["components"]["schemas"][name]
        got = generated["components"]["schemas"][name]
        assert set(got["properties"]) == set(want["properties"]), name
        assert set(got.get("required", [])) == set(want.get("required", [])), name


def test_generated_request_bodies_use_spec_fields() -> None:
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    generated = create_app(Settings(env="development", otp_provider="fake")).openapi()  # type: ignore[call-arg]
    for name in (
        "SpaceCreate",
        "SpaceUpdate",
        "ProjectCreate",
        "ProjectUpdate",
        "MemberRoleChange",
        "InvitationCreate",
    ):
        want = spec["components"]["schemas"][name]
        got = generated["components"]["schemas"][name]
        assert set(got["properties"]) == set(want["properties"]), name
        assert set(got.get("required", [])) == set(want.get("required", [])), name
        assert got.get("additionalProperties") is False, name
