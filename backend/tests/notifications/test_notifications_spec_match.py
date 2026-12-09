"""FastAPI's generated routes for tag ``notifications`` must match docs/openapi.yaml."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from app.config import Settings
from app.main import create_app

SPEC = Path(__file__).resolve().parents[3] / "docs" / "openapi.yaml"
METHODS = {"get", "post", "patch", "put", "delete"}
EXPECTED = {
    "listNotifications",
    "getNotificationPreferences",
    "setNotificationPreferences",
    "markAllNotificationsRead",
    "getNotificationUnreadCount",
    "markNotificationRead",
    "createPushSubscription",
    "deletePushSubscription",
    "getVapidKey",
}
TYPES = {
    "mention",
    "assigned",
    "status_changed",
    "comment",
    "bug_reported",
    "handover",
    "digest",
    "voice_failed",
}


def _ops(doc: dict[str, Any]) -> dict[str, tuple[str, str, int]]:
    out: dict[str, tuple[str, str, int]] = {}
    for path, item in doc["paths"].items():
        for method, op in item.items():
            if method in METHODS and "notifications" in op.get("tags", []):
                ok = min(int(c) for c in op["responses"] if c.startswith("2"))
                out[op["operationId"]] = (method, path, ok)
    return out


def _generated() -> dict[str, Any]:
    return create_app(Settings(env="development", otp_provider="fake")).openapi()  # type: ignore[call-arg]


def _spec() -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    return doc


def test_generated_routes_match_spec() -> None:
    want, got = _ops(_spec()), _ops(_generated())
    assert set(want) == EXPECTED
    assert got == want


def test_query_parameters_match() -> None:
    got = _generated()["paths"]["/v1/notifications"]["get"]["parameters"]
    assert {p["name"] for p in got} == {"cursor", "limit", "unread_only"}


def test_voice_failed_is_in_both_enums() -> None:
    schemas = _spec()["components"]["schemas"]
    notif = set(schemas["Notification"]["properties"]["type"]["enum"])
    prefs = set(schemas["NotificationPrefs"]["properties"]["events"]["items"]["enum"])
    assert notif == prefs == TYPES
    generated = _generated()["components"]["schemas"]
    g_notif = generated["NotificationOut"]["properties"]["type"]["enum"]
    g_prefs = generated["NotificationPrefsModel"]["properties"]["events"]
    assert set(g_notif) == TYPES
    items = g_prefs.get("items") or g_prefs["anyOf"][0]["items"]
    assert set(items["enum"]) == TYPES


def test_schema_fields_match_spec() -> None:
    spec, generated = _spec()["components"]["schemas"], _generated()["components"]["schemas"]
    for spec_name, gen_name in (
        ("Notification", "NotificationOut"),
        ("NotificationPrefs", "NotificationPrefsModel"),
        ("NotificationUnreadCount", "NotificationUnreadCount"),
        ("PushSubscription", "PushSubscriptionIn"),
        ("PushSubscriptionOut", "PushSubscriptionOut"),
        ("VapidKey", "VapidKey"),
    ):
        want, got = spec[spec_name], generated[gen_name]
        assert set(got["properties"]) == set(want["properties"]), spec_name
        assert set(got.get("required", [])) >= set(want.get("required", [])), spec_name
        assert got.get("additionalProperties") is False, spec_name
    target = generated["TargetOut"]["properties"]["kind"]["enum"]
    assert set(target) == set(
        spec["Notification"]["properties"]["target"]["properties"]["kind"]["enum"]
    )


def test_websocket_event_documented() -> None:
    assert "notification.created" in _spec()["x-websocket"]["server_to_client"]
