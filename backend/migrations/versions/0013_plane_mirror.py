"""plane mirror: work_items.origin + nullable created_by

Revision ID: 0013_plane_mirror
Revises: 0012_mcp
Create Date: 2026-11-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013_plane_mirror"
down_revision: str | None = "0012_mcp"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "work_items",
        sa.Column("origin", sa.String(10), server_default="teamhub", nullable=False),
    )
    op.create_check_constraint(
        "ck_work_items_origin", "work_items", "origin IN ('teamhub', 'plane')"
    )
    op.alter_column("work_items", "created_by", existing_type=sa.Uuid(), nullable=True)


def downgrade() -> None:
    # Mirrored items have no creator and cannot exist under the old NOT NULL rule.
    op.execute("DELETE FROM work_items WHERE created_by IS NULL")
    op.alter_column("work_items", "created_by", existing_type=sa.Uuid(), nullable=False)
    op.drop_constraint("ck_work_items_origin", "work_items", type_="check")
    op.drop_column("work_items", "origin")
