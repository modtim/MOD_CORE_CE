#!/usr/bin/env python3
"""CE-CHANGELOG-115-SEED - CE: land the 1.1.5 What's New row on a fresh CE boot.

A fresh CE install has no ChangelogEntry rows, so the What's New page and
GET /v1/changelog show nothing until an admin authors notes. The 1.1.5
release text lives in the CE overlay CHANGELOG.md (shipped verbatim at the
extract root); this module embeds that 1.1.5 section so a CE boot lands it
as a published user_facing row. Idempotent: skips when a row with the
entry's slug or version already exists, so an admin-authored 1.1.5 note or
a second boot never duplicates it.

The body carries the owner-approved CE preview notice for Dorothy (Chat)
and Scarecrow (Agents) under a `### Preview` section at the end.

CE-only: main.py gates the startup call on is_ce_edition(); paid trees
keep their admin-authored feed and their original wording, untouched.

Usage (from inside my_fastapi_app):
  docker exec my_fastapi_app python -m seed_ce_changelog_115

Usage (host, with TEST_DATABASE_URL or DATABASE_URL set):
  python -m seed_ce_changelog_115
"""
from __future__ import annotations

import logging
import sys
from datetime import datetime, timezone

from utils.log_config import configure_logging
configure_logging()
logger = logging.getLogger("seed_ce_changelog_115")

SLUG = "whats-new-in-1-1-5"
VERSION = "1.1.5"
TITLE = "What's New in 1.1.5"
SUMMARY = (
    "Release 1.1.5: more robust update and install paths, several email, audit "
    "and reboot fixes, plus Dorothy (Chat) and Scarecrow (Agents) in preview."
)
TAGS = ["release", "whats-new"]
PUBLISHED_AT = datetime(2026, 12, 29, tzinfo=timezone.utc)

BODY = """
### Added

### Changed

- The update script no longer stops partway through, leaving the platform drained, when the worker helper's permission step fails. It logs a warning and carries on.
- The host-exec paths used by the installer and the update script can be overridden with environment variables. The defaults are unchanged.
- The Plan's concurrent-process limit and the license widget show "no limit" in this edition instead of a huge number.

### Fixed

- A fresh install no longer stops right after the deployment-mode question, and no longer stops on an unset variable in the domain setup step.
- The encrypted store service no longer points at a temporary install folder, so it keeps working after a reboot.
- The identity token is kept across a reboot and a restore redeploy.
- Sending email in this edition no longer fails with "message too large" on every message: a size, recipient or attachment limit of 0 now means no limit.
- Audit records for very long request paths are no longer lost. The event name column is wider and one bad record can no longer drop the whole batch.

### Preview

- Dorothy (Chat) and Scarecrow (Agents) are in preview in this release. They are new, they change often, and things will break. Do not rely on them for work you cannot redo, and expect rough edges and breaking changes between releases.
"""


def entry_fields() -> dict:
    """Field names mirror models.ChangelogEntry columns exactly."""
    return {
        "slug": SLUG,
        "title": TITLE,
        "body": BODY.strip("\n"),
        "version": VERSION,
        "summary": SUMMARY,
        "tags": TAGS,
        "audience": "user_facing",
        "is_published": True,
        "published_at": PUBLISHED_AT,
    }


def ensure(db) -> bool:
    """Insert the 1.1.5 entry once; True when this call created it.

    Idempotent on slug (unique column) and on version: an admin-authored
    row already carrying version 1.1.5 counts as present. The check-then-
    insert serializes under a Postgres advisory transaction lock (same
    pattern as the other boot seeds) so the uvicorn boot workers cannot
    race into a slug UniqueViolation; the loser rolls back and logs one
    INFO line.
    """
    from sqlalchemy import text as _sa_text
    from sqlalchemy.exc import IntegrityError
    from models import ChangelogEntry

    ADVISORY_LOCK_ID = 0x7a8b5c00deadbee6  # noqa: E501
    db.execute(_sa_text("SELECT pg_advisory_xact_lock(:k)"), {"k": ADVISORY_LOCK_ID})
    existing = db.query(ChangelogEntry).filter(
        (ChangelogEntry.slug == SLUG) | (ChangelogEntry.version == VERSION)
    ).first()
    if existing is not None:
        logger.info("skip: 1.1.5 changelog row already present (id=%s)", existing.id)
        return False
    entry = ChangelogEntry(**entry_fields())
    db.add(entry)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        logger.info("skip: 1.1.5 changelog row lost insert race - already present")
        return False
    db.refresh(entry)
    logger.info("created: 1.1.5 changelog row id=%s slug=%s", entry.id, entry.slug)
    return True


def main() -> int:
    import database
    from database import SessionLocal

    database.initialize()
    db = SessionLocal()
    try:
        ensure(db)
        return 0
    except Exception as e:
        logger.error("seed failed: %s", e, exc_info=True)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
