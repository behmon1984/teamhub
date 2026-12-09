"""voice_notes.deadline_at + retry_count (STT redundancy, T10b)

Revision ID: 0007_stt_deadline
Revises: 0005_messaging
Create Date: 2026-11-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_stt_deadline"
down_revision: str | None = "0005_messaging"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("voice_notes", sa.Column("deadline_at", sa.DateTime(timezone=True)))
    op.execute("UPDATE voice_notes SET deadline_at = created_at + interval '600 seconds'")
    op.alter_column("voice_notes", "deadline_at", nullable=False)
    op.add_column(
        "voice_notes",
        sa.Column("retry_count", sa.Integer(), server_default="0", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("voice_notes", "retry_count")
    op.drop_column("voice_notes", "deadline_at")
