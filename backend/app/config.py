"""Application settings.

Secrets are never passed as plain env values: each secret setting ``X`` has a
``X_FILE`` variant (``TEAMHUB_X_FILE``) pointing at a file such as
``/run/secrets/x``. All secret values are ``SecretStr`` so they never leak into
repr(), logs or validation errors.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

SECRETS_DIR = Path("/run/secrets")

AuthMethodName = Literal["email", "phone"]
Locale = Literal["en", "fa"]

# setting name -> required in production
SECRET_FIELDS: dict[str, bool] = {
    "database_url": True,
    "jwt_signing_key": True,
    "master_key": True,
    "stt_worker_token": False,
    "media_url_key": False,
    "resend_api_key": False,
    "smtp_password": False,
    "vapid_private_key": False,
    "vapid_public_key": False,
    "finnotech_client_id": False,
    "finnotech_client_secret": False,
    "finnotech_nid": False,
}


class SecretFileError(RuntimeError):
    """Raised when a secret file is unreadable. Never contains the secret value."""


def _read_secret_file(setting: str, path: str) -> SecretStr:
    try:
        value = Path(path).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise SecretFileError(
            f"cannot read secret file for '{setting}' ({type(exc).__name__})"
        ) from None
    if not value:
        raise SecretFileError(f"secret file for '{setting}' is empty")
    return SecretStr(value)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TEAMHUB_", extra="ignore")

    env: str = "development"
    log_level: str = "INFO"
    log_json: bool = True
    # Language of the texts the server writes for users (notifications, email), server-wide;
    # also the language recorded on new voice notes. TEAMHUB_LOCALE.
    locale: Locale = "en"

    # Auth / OTP
    # Enabled login methods, most preferred first. Comma-separated or a JSON list in
    # TEAMHUB_AUTH_METHODS.
    auth_methods: Annotated[list[AuthMethodName], NoDecode] = ["email"]
    # Lifetime of an emailed code (mail can be slow). SMS codes use otp.OTP_TTL_SECONDS.
    email_otp_ttl_seconds: int = Field(default=600, ge=60, le=3600)
    otp_provider: Literal["finnotech", "fake"] | None = None
    finnotech_base_url: str = "https://api.finnotech.ir"
    # Number of trusted reverse proxies in front of the API that APPEND to X-Forwarded-For
    # (e.g. CDN + reverse proxy = 2). 0 = ignore X-Forwarded-For entirely. The client
    # address is taken counting from the RIGHT, so a client-supplied XFF prefix cannot spoof it.
    trusted_proxy_hops: int = Field(default=0, ge=0, le=5)

    # Browser origins allowed to call the API (Flutter web). Comma-separated or a JSON list in
    # TEAMHUB_CORS_ALLOW_ORIGINS. Empty (default) = no CORS middleware at all.
    cors_allow_origins: Annotated[list[str], NoDecode] = []

    # Media / voice
    media_dir: str = "/var/lib/teamhub/media"
    # Origin used to build absolute signed media URLs (falls back to the request's base URL).
    public_base_url: str | None = None
    media_max_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    # Cap on every other request body (uploads use media_max_bytes + framing overhead).
    max_body_bytes: int = Field(default=1024 * 1024, gt=0)
    # Per-user upload limits (sliding one-hour window) and storage quota; quota 0 = unlimited.
    upload_rate_per_hour: int = Field(default=60, ge=1)
    voice_rate_per_hour: int = Field(default=20, ge=1)
    media_quota_bytes: int = Field(default=2 * 1024**3, ge=0)
    media_url_ttl_seconds: int = Field(default=300, gt=0)
    voice_max_seconds: int = Field(default=300, gt=0)
    stt_lease_seconds: int = Field(default=300, gt=0)
    stt_max_attempts: int = Field(default=3, ge=1)
    # Plane sync (T6)
    # Your Plane instance (TEAMHUB_PLANE_BASE_URL). Empty = Plane calls fail as "not configured".
    plane_base_url: str = ""
    # Reconcile loop period; 0 disables the in-process loop (tests / one-shot CLI use).
    # Production docs: 300.
    plane_reconcile_interval_seconds: int = Field(default=0, ge=0)
    # Client-side pacing per Plane API key (Plane's default limit is 60/min).
    plane_requests_per_minute: int = Field(default=50, ge=1, le=600)
    plane_webhook_rate_per_minute: int = Field(default=300, ge=1)
    # A voice note must have a transcript (or a failure) within this long of being queued.
    stt_deadline_seconds: int = Field(default=600, gt=0)
    # Background sweeper period in seconds; 0 disables it (tests).
    stt_sweep_interval_seconds: int = Field(default=30, ge=0)

    # Notifications (T11). Email is skipped (one warning) while ``email_from`` is unset.
    email_enabled: bool = True
    email_from: str | None = None  # e.g. "TeamHub <noreply@example.com>"
    # Optional https URL of a logo for the email header (TEAMHUB_EMAIL_LOGO_URL); empty = none.
    email_logo_url: str = ""
    resend_base_url: str = "https://api.resend.com"
    # Used for notifications and sign-in codes alike.
    email_backend: Literal["resend", "smtp"] = "resend"
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str | None = None
    smtp_starttls: bool = True
    # Web Push contact: a mailto: or https: URL. The VAPID keys are secrets (below).
    vapid_subject: str | None = None
    # Web Push endpoints are user-supplied URLs the server POSTs to: only these push-service
    # hosts (exact or as a dot-suffix) are accepted, so a subscription cannot point at an
    # internal or arbitrary host (SSRF).
    push_allowed_hosts: list[str] = [
        "fcm.googleapis.com",
        "updates.push.services.mozilla.com",
        "push.services.mozilla.com",
        "notify.windows.com",
        "push.apple.com",
    ]

    # Secrets (value) — normally supplied via the *_FILE variants below.
    database_url: SecretStr | None = None
    jwt_signing_key: SecretStr | None = None
    master_key: SecretStr | None = None
    stt_worker_token: SecretStr | None = None
    media_url_key: SecretStr | None = None
    resend_api_key: SecretStr | None = None
    smtp_password: SecretStr | None = None
    vapid_private_key: SecretStr | None = None  # PEM (EC P-256)
    vapid_public_key: SecretStr | None = None  # base64url uncompressed point
    finnotech_client_id: SecretStr | None = None
    finnotech_client_secret: SecretStr | None = None
    finnotech_nid: SecretStr | None = None

    # *_FILE variants: path to a file holding the secret.
    database_url_file: str | None = Field(default=None)
    jwt_signing_key_file: str | None = Field(default=None)
    master_key_file: str | None = Field(default=None)
    stt_worker_token_file: str | None = Field(default=None)
    media_url_key_file: str | None = Field(default=None)
    resend_api_key_file: str | None = Field(default=None)
    smtp_password_file: str | None = Field(default=None)
    vapid_private_key_file: str | None = Field(default=None)
    vapid_public_key_file: str | None = Field(default=None)
    finnotech_client_id_file: str | None = Field(default=None)
    finnotech_client_secret_file: str | None = Field(default=None)
    finnotech_nid_file: str | None = Field(default=None)

    @field_validator("cors_allow_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip()
            items = json.loads(v) if v.startswith("[") else v.split(",")
            return [str(o).strip().rstrip("/") for o in items if str(o).strip()]
        return v

    @field_validator("auth_methods", mode="before")
    @classmethod
    def _parse_auth_methods(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip()
            v = json.loads(v) if v.startswith("[") else v.split(",")
        if isinstance(v, list):
            items = [str(m).strip().lower() for m in v if str(m).strip()]
            if not items:
                raise ValueError("auth_methods must name at least one of: email, phone")
            return list(dict.fromkeys(items))
        return v

    def missing_mail_settings(self) -> list[str]:
        """Names (never values) of the settings still needed to deliver mail."""
        missing = [] if self.email_from else ["TEAMHUB_EMAIL_FROM"]
        if self.email_backend == "resend":
            if self.resend_api_key is None:
                missing.append("TEAMHUB_RESEND_API_KEY_FILE")
            return missing
        if not self.smtp_host:
            missing.append("TEAMHUB_SMTP_HOST")
        if not self.smtp_username:
            missing.append("TEAMHUB_SMTP_USERNAME")
        if self.smtp_password is None:
            missing.append("TEAMHUB_SMTP_PASSWORD_FILE")
        return missing

    @property
    def is_production(self) -> bool:
        return self.env.lower() == "production"

    @property
    def effective_otp_provider(self) -> Literal["finnotech", "fake"]:
        """Explicit setting, else ``finnotech`` in production and ``fake`` elsewhere."""
        if self.otp_provider is not None:
            return self.otp_provider
        return "finnotech" if self.is_production else "fake"

    @model_validator(mode="before")
    @classmethod
    def _load_secret_files(cls, data: Any) -> Any:
        values: dict[str, Any] = dict(data) if isinstance(data, dict) else {}
        for name, required in SECRET_FIELDS.items():
            file_key = f"{name}_file"
            path = values.get(file_key)
            if path and not values.get(name):
                values[name] = _read_secret_file(name, str(path))
            elif required and not values.get(name):
                # In production a default /run/secrets/<name> is expected.
                default = SECRETS_DIR / name
                env = str(values.get("env", "development")).lower()
                if env == "production":
                    values[name] = _read_secret_file(name, str(default))
        return values


@lru_cache
def get_settings() -> Settings:
    return Settings()
