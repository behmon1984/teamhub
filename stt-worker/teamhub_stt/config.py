"""Worker settings (prefix ``TEAMHUB_STT_``).

The API token is never a plain env value: ``TEAMHUB_STT_WORKER_TOKEN_FILE`` points at a
file (compose secret). The value is a ``SecretStr`` and error messages never contain it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIB = 1024 * 1024


class SecretFileError(RuntimeError):
    """A secret file is unreadable or empty. Never contains the secret value."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TEAMHUB_STT_", extra="ignore")

    api_base_url: str = "http://api:8000"
    worker_token_file: Path = Path("/run/secrets/stt_worker_token")
    worker_token: SecretStr = Field(default=SecretStr(""), repr=False)

    ssh_host: str = Field(min_length=1)  # remote STT host name/IP; no default on purpose
    ssh_port: int = 22
    ssh_user: str = "transcribe"
    ssh_key: Path = Path("/run/secrets/stt_ssh_key")
    known_hosts: Path = Path("/run/secrets/stt_known_hosts")
    lang: Literal["fa", "en", "auto"] = "fa"

    poll_interval_seconds: float = Field(default=5.0, gt=0)
    max_backoff_seconds: float = Field(default=60.0, gt=0)
    request_timeout_seconds: float = Field(default=30.0, gt=0)
    download_timeout_seconds: float = Field(default=120.0, gt=0)
    ssh_timeout_seconds: float = Field(default=20 * 60.0, gt=0)
    max_audio_bytes: int = Field(default=10 * MIB, gt=0)

    # Local fallback engine (faster-whisper in a subprocess). Disabled unless the directory
    # exists and contains model.bin (fill it with ``python -m teamhub_stt.fetch_model``).
    local_model_dir: Path | None = None
    local_threads: int = Field(default=2, ge=1, le=64)
    # After the remote host is found unreachable, skip it this long and go straight to local.
    remote_cooldown_seconds: float = Field(default=300.0, ge=0)
    log_level: str = "INFO"

    @model_validator(mode="after")
    def _load_token(self) -> Settings:
        if not self.worker_token.get_secret_value():
            try:
                value = self.worker_token_file.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise SecretFileError(
                    f"cannot read worker token file ({type(exc).__name__})"
                ) from None
            if not value:
                raise SecretFileError("worker token file is empty")
            self.worker_token = SecretStr(value)
        return self
