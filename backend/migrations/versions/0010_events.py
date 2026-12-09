"""events feed, issue_cache.completed_at, cycle_cache

Revision ID: 0010_events
Revises: 0009_notifications
Create Date: 2026-11-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010_events"
down_revision: str | None = "0009_notifications"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NOW = sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "events",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), primary_key=True),
        sa.Column(
            "space_id", sa.Uuid(), sa.ForeignKey("spaces.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("type", sa.String(60), nullable=False),
        sa.Column("summary", sa.Text(), server_default="", nullable=False),
        sa.Column("payload", postgresql.JSONB(), server_default="{}", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.CheckConstraint(
            "source IN ('plane_webhook','reconcile','mcp','system','stt')", name="ck_events_source"
        ),
    )
    op.create_index(
        "ix_events_space_created",
        "events",
        ["space_id", sa.text("created_at DESC"), sa.text("id DESC")],
    )

    op.add_column(
        "issue_cache", sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.execute(
        "UPDATE issue_cache SET completed_at = COALESCE(plane_updated_at, synced_at) "
        "WHERE state_group = 'completed'"
    )

    op.create_table(
        "cycle_cache",
        sa.Column(
            "space_id",
            sa.Uuid(),
            sa.ForeignKey("spaces.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("plane_cycle_id", sa.String(64), primary_key=True),
        sa.Column(
            "project_id",
            sa.Uuid(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=True),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("synced_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
    )
    op.create_index("ix_cycle_cache_project_id", "cycle_cache", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_cycle_cache_project_id", table_name="cycle_cache")
    op.drop_table("cycle_cache")
    op.drop_column("issue_cache", "completed_at")
    op.drop_index("ix_events_space_created", table_name="events")
    op.drop_table("events")
