"""email login: nullable phones, unique user email, email invitations and OTP challenges

Revision ID: 0014_email_login
Revises: 0013_plane_mirror
Create Date: 2026-12-08
"""

import os
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014_email_login"
down_revision: str | None = "0013_plane_mirror"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PHONE_TABLES = ("users", "invitations", "otp_challenges")
_REVIEWED_ENV = "TEAMHUB_0014_EMAILS_REVIEWED"


def _refuse_unreviewed_emails() -> None:
    """Stored emails were never verified: an operator must confirm them. Report a count only."""
    count = (
        op.get_bind()
        .execute(sa.text("SELECT count(*) FROM users WHERE email IS NOT NULL"))
        .scalar_one()
    )
    if count and os.environ.get(_REVIEWED_ENV) != "1":
        raise RuntimeError(
            f"cannot upgrade: {count} user(s) have an email set. Emails were self-set without "
            "verification and become sign-in identifiers; nothing was changed. Either review and "
            "clear them (UPDATE users SET email = NULL ..., or correct one with "
            f"`python -m app.cli set-email`), or re-run with {_REVIEWED_ENV}=1 once every stored "
            "address is confirmed to belong to its user."
        )


def _refuse_duplicate_emails() -> None:
    """Never drop or merge data: report user ids (not addresses) and stop."""
    groups = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT string_agg(id::text, ', ' ORDER BY created_at) FROM users "
                "WHERE email IS NOT NULL GROUP BY lower(email) HAVING count(*) > 1"
            )
        )
        .scalars()
        .all()
    )
    if groups:
        raise RuntimeError(
            f"cannot upgrade: {len(groups)} email address(es) are shared by several users "
            "(case-insensitive). Fix users.email first; nothing was changed. User ids: "
            + " | ".join(groups)
        )


def upgrade() -> None:
    _refuse_unreviewed_emails()
    _refuse_duplicate_emails()

    op.alter_column("users", "phone", existing_type=sa.String(16), nullable=True)
    op.create_index("uq_users_email_lower", "users", [sa.text("lower(email)")], unique=True)
    op.create_check_constraint(
        "ck_users_identifier", "users", "phone IS NOT NULL OR email IS NOT NULL"
    )

    op.alter_column("invitations", "phone", existing_type=sa.String(16), nullable=True)
    op.add_column("invitations", sa.Column("email", sa.String(254), nullable=True))
    op.create_check_constraint(
        "ck_invitations_identifier", "invitations", "num_nonnulls(phone, email) = 1"
    )
    op.create_index("ix_invitations_email_lower", "invitations", [sa.text("lower(email)")])

    op.alter_column("otp_challenges", "phone", existing_type=sa.String(16), nullable=True)
    op.add_column("otp_challenges", sa.Column("email", sa.String(254), nullable=True))
    op.create_check_constraint(
        "ck_otp_challenges_identifier", "otp_challenges", "num_nonnulls(phone, email) = 1"
    )
    op.create_index("ix_otp_challenges_email_created", "otp_challenges", ["email", "created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    counts = {
        table: bind.execute(
            sa.text(f"SELECT count(*) FROM {table} WHERE phone IS NULL")  # noqa: S608
        ).scalar_one()
        for table in _PHONE_TABLES
    }
    if any(counts.values()):
        found = ", ".join(f"{table}: {n}" for table, n in counts.items() if n)
        raise RuntimeError(
            f"cannot downgrade: rows without a phone exist ({found}). Give them a phone or "
            "delete them first (otp_challenges rows are short-lived codes); nothing was changed."
        )

    op.drop_index("ix_otp_challenges_email_created", table_name="otp_challenges")
    op.drop_constraint("ck_otp_challenges_identifier", "otp_challenges", type_="check")
    op.drop_column("otp_challenges", "email")
    op.alter_column("otp_challenges", "phone", existing_type=sa.String(16), nullable=False)

    op.drop_index("ix_invitations_email_lower", table_name="invitations")
    op.drop_constraint("ck_invitations_identifier", "invitations", type_="check")
    op.drop_column("invitations", "email")
    op.alter_column("invitations", "phone", existing_type=sa.String(16), nullable=False)

    op.drop_constraint("ck_users_identifier", "users", type_="check")
    op.drop_index("uq_users_email_lower", table_name="users")
    op.alter_column("users", "phone", existing_type=sa.String(16), nullable=False)
