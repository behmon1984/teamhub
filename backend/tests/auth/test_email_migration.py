"""Migration 0014_email_login: round trip and its refusals to touch data."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import asyncpg  # type: ignore[import-untyped]
import pytest
from alembic import command
from conftest import alembic_config

BEFORE = "0013_plane_mirror"
REVIEWED = "TEAMHUB_0014_EMAILS_REVIEWED"


@pytest.fixture
async def conn(db_url: str) -> AsyncIterator[asyncpg.Connection]:
    connection = await asyncpg.connect(db_url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        yield connection
    finally:
        # Leave the shared test database empty and at head whatever happened.
        await connection.execute("TRUNCATE users, otp_challenges, spaces CASCADE")
        await connection.close()
        await asyncio.to_thread(command.upgrade, alembic_config(db_url), "head")


async def _nullable(conn: asyncpg.Connection) -> dict[str, str]:
    rows = await conn.fetch(
        "SELECT table_name || '.' || column_name AS col, is_nullable "
        "FROM information_schema.columns "
        "WHERE table_name IN ('users', 'invitations', 'otp_challenges') "
        "AND column_name IN ('phone', 'email')"
    )
    return {r["col"]: r["is_nullable"] for r in rows}


async def _version(conn: asyncpg.Connection) -> str:
    return str(await conn.fetchval("SELECT version_num FROM alembic_version"))


async def test_up_down_up(
    db_url: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(REVIEWED, "1")
    cfg = alembic_config(db_url)
    await asyncio.to_thread(command.downgrade, cfg, BEFORE)
    assert await _nullable(conn) == {
        "users.phone": "NO",
        "users.email": "YES",
        "invitations.phone": "NO",
        "otp_challenges.phone": "NO",
    }
    # existing phone users, with and without an email, survive untouched
    await conn.execute(
        "INSERT INTO users (phone, name, email) VALUES "
        "('09120000001', 'a', 'Mixed@Example.com'), ('09120000002', 'b', NULL)"
    )
    await asyncio.to_thread(command.upgrade, cfg, "head")
    assert set((await _nullable(conn)).values()) == {"YES"}
    assert len(await _nullable(conn)) == 6
    assert await conn.fetchval("SELECT email FROM users WHERE name = 'a'") == "Mixed@Example.com"
    for bad, error in (
        ("INSERT INTO users (name) VALUES ('x')", asyncpg.CheckViolationError),
        (
            "INSERT INTO users (name, email) VALUES ('x', 'mixed@example.com')",
            asyncpg.UniqueViolationError,
        ),
        ("INSERT INTO otp_challenges (expires_at) VALUES (now())", asyncpg.CheckViolationError),
        (
            "INSERT INTO otp_challenges (phone, email, expires_at) "
            "VALUES ('09120000001', 'a@example.com', now())",
            asyncpg.CheckViolationError,
        ),
    ):
        with pytest.raises(error):
            await conn.execute(bad)


async def test_upgrade_refuses_duplicate_emails(
    db_url: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(REVIEWED, "1")  # a review does not waive the duplicate check
    cfg = alembic_config(db_url)
    await asyncio.to_thread(command.downgrade, cfg, BEFORE)
    await conn.execute(
        "INSERT INTO users (phone, name, email) VALUES "
        "('09120000001', 'a', 'Dup@Example.com'), ('09120000002', 'b', 'dup@example.com')"
    )
    with pytest.raises(RuntimeError, match="shared by several users") as exc:
        await asyncio.to_thread(command.upgrade, cfg, "head")
    assert "example.com" not in str(exc.value).lower()  # ids only, never addresses
    assert await _version(conn) == BEFORE
    assert await conn.fetchval("SELECT count(*) FROM users WHERE email IS NOT NULL") == 2


async def test_upgrade_refuses_unreviewed_emails(
    db_url: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(REVIEWED, raising=False)
    cfg = alembic_config(db_url)
    await asyncio.to_thread(command.downgrade, cfg, BEFORE)
    await conn.execute(
        "INSERT INTO users (phone, name, email) VALUES "
        "('09120000001', 'a', 'Squat@Example.com'), ('09120000002', 'b', NULL)"
    )
    schema = await _nullable(conn)
    with pytest.raises(RuntimeError, match=r"1 user\(s\) have an email set") as exc:
        await asyncio.to_thread(command.upgrade, cfg, "head")
    message = str(exc.value)
    assert REVIEWED in message
    assert "example.com" not in message.lower()
    assert str(await conn.fetchval("SELECT id FROM users WHERE name = 'a'")) not in message
    assert await _version(conn) == BEFORE
    assert await _nullable(conn) == schema
    assert schema["users.phone"] == "NO"
    assert await conn.fetchval("SELECT email FROM users WHERE name = 'a'") == "Squat@Example.com"


@pytest.mark.parametrize(("email", "reviewed"), [("a@example.com", "1"), (None, None)])
async def test_upgrade_allows_reviewed_or_no_emails(
    db_url: str,
    conn: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    email: str | None,
    reviewed: str | None,
) -> None:
    if reviewed is None:
        monkeypatch.delenv(REVIEWED, raising=False)
    else:
        monkeypatch.setenv(REVIEWED, reviewed)
    cfg = alembic_config(db_url)
    await asyncio.to_thread(command.downgrade, cfg, BEFORE)
    await conn.execute(
        "INSERT INTO users (phone, name, email) VALUES ('09120000001', 'a', $1)", email
    )
    await asyncio.to_thread(command.upgrade, cfg, "head")
    assert await _version(conn) == "0014_email_login"
    assert await conn.fetchval("SELECT email FROM users") == email


async def test_downgrade_refuses_rows_without_phone(db_url: str, conn: asyncpg.Connection) -> None:
    cfg = alembic_config(db_url)
    await conn.execute("INSERT INTO users (name, email) VALUES ('e', 'only@example.com')")
    with pytest.raises(RuntimeError, match="rows without a phone exist"):
        await asyncio.to_thread(command.downgrade, cfg, BEFORE)
    assert await _version(conn) == "0014_email_login"
    assert await conn.fetchval("SELECT count(*) FROM users") == 1
