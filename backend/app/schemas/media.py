"""Request/response models for media, voice and the internal STT API (docs/openapi.yaml)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.models import AttachmentKind, VoiceStatus


class AttachmentOut(BaseModel):
    id: uuid.UUID
    filename: str
    content_type: str
    size_bytes: int
    kind: AttachmentKind
    width: int | None = None
    height: int | None = None
    created_at: datetime


class AttachmentUrl(BaseModel):
    url: str
    expires_at: datetime


class VoiceNoteOut(BaseModel):
    id: uuid.UUID
    status: VoiceStatus
    transcript: str | None = None
    language: str = "fa"
    duration_seconds: float | None = None
    audio_url: str
    error: str | None = None
    created_at: datetime


class SttJob(BaseModel):
    job_id: uuid.UUID
    voice_id: uuid.UUID
    audio_url: str
    duration_seconds: float | None = None
    attempt: int
    lease_expires_at: datetime
    deadline_at: datetime


class SttResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["done", "failed"]
    transcript: str | None = Field(default=None, max_length=200_000)
    duration_seconds: float | None = Field(default=None, ge=0, le=86_400)
    error: str | None = Field(default=None, max_length=2000)
    retryable: bool = True
