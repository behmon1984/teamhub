"""media + voice: attachments, voice_notes, stt_jobs

Revision ID: 0006_media_voice
Revises: 0003_tenancy
Create Date: 2026-11-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006_media_voice"
down_revision: str | None = "0003_tenancy"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID_PK = sa.text("gen_random_uuid()")
_NOW = sa.text("now()")
_STATUSES = ("queued", "processing", "done", "failed")


def _enum(name: str, *values: str) -> postgresql.ENUM:
    return postgresql.ENUM(*values, name=name, create_type=False)


def upgrade() -> None:
    bind = op.get_bind()
    postgresql.ENUM("image", "video", "audio", name="attachment_kind").create(bind)
    postgresql.ENUM(*_STATUSES, name="voice_status").create(bind)
    postgresql.ENUM(*_STATUSES, name="stt_job_status").create(bind)

    op.create_table(
        "attachments",
        sa.Column("id", sa.Uuid(), server_default=_UUID_PK, primary_key=True),
        sa.Column("space_id", sa.Uuid(), sa.ForeignKey("spaces.id", ondelete="CASCADE")),
        sa.Column(
            "uploader_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("filename", sa.String(120), nullable=False),
        sa.Column("content_type", sa.String(100), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("kind", _enum("attachment_kind", "image", "video", "audio"), nullable=False),
        sa.Column("width", sa.Integer()),
        sa.Column("height", sa.Integer()),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("storage_key", sa.String(128), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.Column("linked_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_attachments_space_id", "attachments", ["space_id"])
    op.create_index("ix_attachments_uploader_id", "attachments", ["uploader_id"])
    op.create_index(
        "ix_attachments_unlinked",
        "attachments",
        ["created_at"],
        postgresql_where=sa.text("linked_at IS NULL"),
    )

    op.create_table(
        "voice_notes",
        sa.Column("id", sa.Uuid(), server_default=_UUID_PK, primary_key=True),
        sa.Column("space_id", sa.Uuid(), sa.ForeignKey("spaces.id", ondelete="CASCADE")),
        sa.Column(
            "author_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "attachment_id",
            sa.Uuid(),
            sa.ForeignKey("attachments.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("duration_seconds", sa.Float()),
        sa.Column("status", _enum("voice_status", *_STATUSES), nullable=False),
        sa.Column("transcript", sa.Text()),
        sa.Column("language", sa.String(8), server_default="fa", nullable=False),
        sa.Column("error", sa.String(500)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
    )
    op.create_index("ix_voice_notes_space_id", "voice_notes", ["space_id"])
    op.create_index("ix_voice_notes_author_id", "voice_notes", ["author_id"])

    op.create_table(
        "stt_jobs",
        sa.Column("id", sa.Uuid(), server_default=_UUID_PK, primary_key=True),
        sa.Column(
            "voice_id",
            sa.Uuid(),
            sa.ForeignKey("voice_notes.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("status", _enum("stt_job_status", *_STATUSES), nullable=False),
        sa.Column("attempt", sa.Integer(), server_default="0", nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.Column("last_error", sa.String(500)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
    )
    op.create_index("ix_stt_jobs_due", "stt_jobs", ["status", "next_attempt_at"])


def downgrade() -> None:
    op.drop_table("stt_jobs")
    op.drop_table("voice_notes")
    op.drop_table("attachments")
    bind = op.get_bind()
    postgresql.ENUM(name="stt_job_status").drop(bind)
    postgresql.ENUM(name="voice_status").drop(bind)
    postgresql.ENUM(name="attachment_kind").drop(bind)
