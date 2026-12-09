"""DB-free check: the response models serialise to what docs/openapi.yaml allows (THUB-33)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from test_contract_conformance import assert_conforms

from app.notifications.schemas import NotificationPrefsModel
from app.schemas.auth import Me, OtpSendAccepted, SessionList, SessionOut, TokenPair

NOW = datetime.now(UTC)


def _me() -> Me:
    return Me(
        id=uuid.uuid4(),
        phone="09123456789",
        name="x",
        email=None,
        is_superadmin=False,
        notification_prefs=NotificationPrefsModel(
            in_app=True, email=False, web_push=False, events=["mention"]
        ),
        created_at=NOW,
    )


def test_otp_send_accepted() -> None:
    body = OtpSendAccepted(retry_after_seconds=120).model_dump(mode="json")
    assert_conforms("/v1/auth/otp/send", "post", 202, body)


def test_token_pair_and_me() -> None:
    me = _me()
    pair = TokenPair(
        access_token="a",
        expires_in=900,
        refresh_token="r" * 20,
        refresh_expires_at=NOW,
        session_id=uuid.uuid4(),
        user=me,
    )
    body = pair.model_dump(mode="json")
    assert body["token_type"] == "Bearer"
    assert_conforms("/v1/auth/otp/verify", "post", 200, body)
    assert_conforms("/v1/auth/refresh", "post", 200, body)
    assert_conforms("/v1/me", "get", 200, me.model_dump(mode="json"))
    assert_conforms("/v1/me", "patch", 200, me.model_dump(mode="json"))


def test_session_list_omits_null_strings() -> None:
    session = SessionOut(
        id=uuid.uuid4(),
        device_name=None,
        user_agent=None,
        ip=None,
        created_at=NOW,
        last_used_at=NOW,
        current=True,
    )
    body = SessionList(items=[session]).model_dump(mode="json")
    assert "device_name" not in body["items"][0]
    assert_conforms("/v1/me/sessions", "get", 200, body)
