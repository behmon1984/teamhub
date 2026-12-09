"""Admin CLI (``python -m app.cli <command>``; also referred to as ``teamhub-admin``).

    create-superadmin (--phone 09... | --email a@example.com) --name "..."
    set-email --phone 09... --email a@example.com
    plane-link <space-slug> <plane-workspace-slug>   # key + webhook secret via hidden prompt/stdin
    plane-unlink <space-slug>
    plane-reconcile [--space <space-slug>] [--full]
    plane-mirror-backfill [--space <space-slug>] [--apply]
    email-preview --kind otp|notification [--locale fa|en]   # HTML to stdout, sends nothing
    media-gc [--apply] [--older-than-hours N] [--orphan-voice-hours N] [--dry-run]

Secrets are never accepted as arguments or printed.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.email import mask_email, normalize_email
from app.auth.identifier import Identifier
from app.auth.phone import normalize_phone
from app.config import Settings, get_settings
from app.crypto import CryptoError
from app.media.gc import GcResult, collect_orphan_voice, collect_unlinked
from app.models import IssueCache, Project, Space, User, WorkItem
from app.notifications.email_template import render_otp_html
from app.notifications.mailer import render
from app.plane_sync.link import LinkError, link_space, space_by_slug, unlink_space
from app.plane_sync.mirror import ensure_mirrored_work_item
from app.plane_sync.reconcile import ReconcileResult, reconcile_all, reconcile_space
from app.plane_sync.service import PlaneEnv, PlaneNotLinked


def _database_url(settings: Settings) -> str:
    if settings.database_url is None:
        raise RuntimeError("database_url is not configured (TEAMHUB_DATABASE_URL[_FILE])")
    return settings.database_url.get_secret_value()


class UserEmailError(Exception):
    """Messages never contain the phone or the email."""


async def set_email(phone: str, email: str) -> bool:
    """Set the sign-in email of the user with ``phone``. False if it already was that."""
    engine = create_async_engine(_database_url(get_settings()))
    taken = UserEmailError("another user already has this email")
    try:
        async with engine.begin() as conn:
            row = (
                await conn.execute(
                    select(User.id, User.email).where(User.phone == phone).with_for_update()
                )
            ).first()
            if row is None:
                raise UserEmailError("no user with this phone")
            if row.email == email:
                return False
            if await conn.scalar(
                select(User.id).where(func.lower(User.email) == email, User.id != row.id)
            ):
                raise taken
            await conn.execute(update(User).where(User.id == row.id).values(email=email))
            return True
    except IntegrityError:  # lost a race for the unique index
        raise taken from None
    finally:
        await engine.dispose()


async def create_superadmin(identifier: Identifier, name: str) -> bool:
    """Insert the superadmin if the identifier is new. Returns True if created."""
    engine = create_async_engine(_database_url(get_settings()))
    try:
        async with engine.begin() as conn:
            result = await conn.execute(
                insert(User)
                .values(**{identifier.kind: identifier.value}, name=name, is_superadmin=True)
                .on_conflict_do_nothing()  # unique phone or unique lower(email)
                .returning(User.id)
            )
            return result.first() is not None
    finally:
        await engine.dispose()


async def _with_sessionmaker(settings: Settings, fn):  # type: ignore[no-untyped-def]
    engine = create_async_engine(_database_url(settings))
    try:
        return await fn(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()


async def media_gc(hours: float, apply: bool) -> GcResult:
    settings = get_settings()
    engine = create_async_engine(_database_url(settings))
    try:
        async with AsyncSession(engine) as db:
            return await collect_unlinked(
                db, settings.media_dir, older_than=timedelta(hours=hours), apply=apply
            )
    finally:
        await engine.dispose()


async def media_gc_orphan_voice(hours: float, apply: bool) -> GcResult:
    settings = get_settings()
    engine = create_async_engine(_database_url(settings))
    try:
        async with AsyncSession(engine) as db:
            return await collect_orphan_voice(
                db, settings.media_dir, older_than=timedelta(hours=hours), apply=apply
            )
    finally:
        await engine.dispose()


async def plane_link(
    slug: str, workspace: str, api_key: str, webhook_secret: str, env: PlaneEnv
) -> str:
    """Validate + store the link. Returns the line to print (never contains a secret)."""

    async def run(sm: async_sessionmaker[AsyncSession]) -> str:
        async with sm() as db:
            space = await space_by_slug(db, slug)
            await link_space(db, env, space, workspace, api_key, webhook_secret)
            return f"linked {space.slug} to {workspace}"

    return str(await _with_sessionmaker(env.settings, run))


async def plane_unlink(slug: str, settings: Settings) -> str:
    async def run(sm: async_sessionmaker[AsyncSession]) -> str:
        async with sm() as db:
            space = await space_by_slug(db, slug)
            removed = await unlink_space(db, space.id)
            return f"unlinked {space.slug}" if removed else f"{space.slug} was not linked"

    return str(await _with_sessionmaker(settings, run))


async def plane_reconcile(slug: str | None, env: PlaneEnv, *, full: bool) -> list[str]:
    async def run(sm: async_sessionmaker[AsyncSession]) -> list[str]:
        results: dict[str, ReconcileResult] = {}
        if slug is None:
            by_id = await reconcile_all(sm, env, full=full)
            async with sm() as db:
                slugs = dict(
                    (await db.execute(select(Space.id, Space.slug).where(Space.id.in_(by_id))))
                    .tuples()
                    .all()
                )
            for sid, res in by_id.items():
                results[slugs.get(sid, str(sid))] = res
        else:
            async with sm() as db:
                space = await space_by_slug(db, slug)
            try:
                results[space.slug] = await reconcile_space(sm, env, space.id, full=full)
            except PlaneNotLinked:
                raise LinkError(f"space '{slug}' is not linked to Plane") from None
        return [
            f"{name}: " + (f"error {r.error}" if r.error else _summary(r))
            for name, r in results.items()
        ]

    return list(await _with_sessionmaker(env.settings, run))


async def plane_mirror_backfill(slug: str | None, apply: bool, settings: Settings) -> list[str]:
    """Mirror every cached Plane issue that has no work item. Counts only; dry-run by default."""

    async def run(sm: async_sessionmaker[AsyncSession]) -> list[str]:
        async with sm() as db:
            spaces = (
                [await space_by_slug(db, slug)]
                if slug
                else list(await db.scalars(select(Space).where(Space.deleted_at.is_(None))))
            )
        lines: list[str] = []
        for space in spaces:
            async with sm() as db:
                rows = list(
                    await db.scalars(
                        select(IssueCache)
                        .outerjoin(
                            WorkItem,
                            (WorkItem.space_id == IssueCache.space_id)
                            & (WorkItem.plane_issue_id == IssueCache.plane_issue_id),
                        )
                        .where(IssueCache.space_id == space.id, WorkItem.id.is_(None))
                        .order_by(IssueCache.plane_issue_id)
                    )
                )
                projects = {
                    p.id: p
                    for p in await db.scalars(
                        select(Project).where(
                            Project.space_id == space.id, Project.deleted_at.is_(None)
                        )
                    )
                }
                missing = [r for r in rows if r.project_id in projects]
                created = 0
                if apply:
                    for r in missing:
                        if await ensure_mirrored_work_item(
                            db, space.id, projects[r.project_id], r, created_at=r.plane_updated_at
                        ):
                            created += 1
                    await db.commit()
            verb = "mirrored" if apply else "would mirror"
            lines.append(f"{space.slug}: {verb} {created if apply else len(missing)} issue(s)")
        return lines

    return list(await _with_sessionmaker(settings, run))


def _summary(r: ReconcileResult) -> str:
    return f"ok projects={r.projects} upserted={r.upserted} deleted={r.deleted} mapped={r.mapped}"


def _read_two_secrets() -> tuple[str, str]:
    """Hidden prompts on a TTY; otherwise two lines on stdin (API key, then webhook secret)."""
    if sys.stdin.isatty():
        return getpass.getpass("Plane API key: "), getpass.getpass("Webhook secret: ")
    lines = sys.stdin.read().splitlines()
    if len(lines) < 2:
        raise LinkError("expected the API key and the webhook secret on two stdin lines")
    return lines[0].strip(), lines[1].strip()


def main(argv: list[str] | None = None, *, env: PlaneEnv | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create-superadmin")
    who = p.add_mutually_exclusive_group(required=True)
    who.add_argument("--phone")
    who.add_argument("--email")
    p.add_argument("--name", required=True)
    p = sub.add_parser("set-email", help="add a sign-in email to an existing user")
    p.add_argument("--phone", required=True)
    p.add_argument("--email", required=True)
    p = sub.add_parser("plane-link")
    p.add_argument("space", help="TeamHub space slug")
    p.add_argument("workspace", help="Plane workspace slug")
    p = sub.add_parser("plane-unlink")
    p.add_argument("space", help="TeamHub space slug")
    p = sub.add_parser("plane-reconcile")
    p.add_argument("--space", default=None, help="space slug (default: every linked space)")
    p.add_argument("--full", action="store_true", help="scan every issue (detects deletions)")
    b = sub.add_parser("plane-mirror-backfill", help="mirror cached Plane issues (dry-run default)")
    b.add_argument("--space", default=None, help="space slug (default: every space)")
    b.add_argument("--apply", action="store_true", help="really write (default: dry-run)")
    g = sub.add_parser("media-gc", help="delete unlinked uploads (dry-run unless --apply)")
    g.add_argument("--apply", action="store_true", help="really delete (default: dry-run)")
    g.add_argument("--older-than-hours", type=float, default=24.0)
    g.add_argument(
        "--orphan-voice-hours",
        type=float,
        default=None,
        help="also delete voice notes referenced by nothing and older than N hours (opt-in)",
    )
    g.add_argument("--dry-run", action="store_true", help="only count; overrides --apply")
    e = sub.add_parser("email-preview", help="print a sample email as HTML to stdout (no sending)")
    e.add_argument("--kind", choices=("otp", "notification"), required=True)
    e.add_argument("--locale", choices=("fa", "en"), default="en")
    args = parser.parse_args(argv)

    if args.cmd == "email-preview":
        logo = get_settings().email_logo_url
        if args.kind == "otp":
            print(render_otp_html(code="123456", minutes=10, locale=args.locale, logo_url=logo))
        else:
            _, doc = render("Sample title", "Sample body.\nSecond line.", None, args.locale, logo)
            print(doc)
        return 0

    if args.cmd == "media-gc":
        apply = args.apply and not args.dry_run
        result = asyncio.run(media_gc(args.older_than_hours, apply))
        verb = "deleted" if result.applied else "would delete"
        print(f"{verb} {result.count} unlinked upload(s), {result.bytes_total} bytes")
        if args.orphan_voice_hours is not None:
            voice = asyncio.run(media_gc_orphan_voice(args.orphan_voice_hours, apply))
            verb = "deleted" if voice.applied else "would delete"
            print(f"{verb} {voice.count} orphan voice note(s), {voice.bytes_total} bytes")
        return 0

    if args.cmd == "plane-mirror-backfill":
        try:
            lines = asyncio.run(plane_mirror_backfill(args.space, args.apply, get_settings()))
        except (LinkError, RuntimeError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print("\n".join(lines) if lines else "no spaces")
        return 0

    if args.cmd in ("create-superadmin", "set-email"):
        try:
            phone = None if args.phone is None else normalize_phone(args.phone)
            email = None if args.email is None else normalize_email(args.email)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.cmd == "create-superadmin":
            identifier = Identifier.of(phone=phone, email=email)
            created = asyncio.run(create_superadmin(identifier, args.name.strip()))
            print("created" if created else "exists")
            return 0
        try:
            changed = asyncio.run(set_email(str(phone), str(email)))  # both are required
        except UserEmailError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"{'set' if changed else 'unchanged'}: {mask_email(str(email))}")
        return 0

    settings = get_settings()
    env = env or PlaneEnv(settings)
    try:
        if args.cmd == "plane-link":
            key, secret = _read_two_secrets()
            print(asyncio.run(plane_link(args.space, args.workspace, key, secret, env)))
        elif args.cmd == "plane-unlink":
            print(asyncio.run(plane_unlink(args.space, settings)))
        else:
            lines = asyncio.run(plane_reconcile(args.space, env, full=args.full))
            print("\n".join(lines) if lines else "no linked spaces")
            return 1 if any(": error " in line for line in lines) else 0
    except (LinkError, CryptoError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except RuntimeError as exc:  # missing database_url
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
