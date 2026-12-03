#!/usr/bin/env python3
"""CE-CHANGELOG-113-SEED - CE: land the 1.1.3 What's New row on a fresh CE boot.

A fresh CE install has no ChangelogEntry rows, so the What's New page and
GET /v1/changelog show nothing until an admin authors notes. The 1.1.3
release text is owner-approved and lives in the CE overlay CHANGELOG.md
(shipped verbatim at the extract root); this module embeds that 1.1.3
section so a CE boot lands it as a published user_facing row. Idempotent:
skips when a row with the entry's slug or version already exists, so an
admin-authored 1.1.3 note or a second boot never duplicates it.

CE-only: main.py gates the startup call on is_ce_edition(); paid trees
keep their admin-authored feed and their original wording, untouched.

Usage (from inside my_fastapi_app):
  docker exec my_fastapi_app python -m seed_ce_changelog_113

Usage (host, with TEST_DATABASE_URL or DATABASE_URL set):
  python -m seed_ce_changelog_113
"""
from __future__ import annotations

import logging
import sys
from datetime import datetime, timezone

from utils.log_config import configure_logging
configure_logging()
logger = logging.getLogger("seed_ce_changelog_113")

SLUG = "whats-new-in-1-1-3"
VERSION = "1.1.3"
TITLE = "What's New in 1.1.3"
SUMMARY = (
    "Apps can list and download files inside their allowed folders, read "
    "effective access and receive permission webhooks; runs started on behalf "
    "of a person carry that person's verified identity; and keep-warm daemon "
    "mode, encrypted vector storage and per-account GPU separation land."
)
TAGS = ["release", "whats-new"]
PUBLISHED_AT = datetime(2026, 12, 3, tzinfo=timezone.utc)

BODY = """
### Added

- Apps can list and download the contents of files inside their allowed folders, using their app key.
- Keep-warm daemon mode (off by default): a node can keep a long-lived server running inside its warm container instead of starting fresh for each call. The node author must declare the node stateless, name the server command and may add a reset command that runs after every call. A tenant admin must also switch on worker.warm_daemon_enabled, in addition to worker.warm_pool_enabled. A daemon container never serves another tenant, its files are wiped and verified empty between calls, and it is stopped if the server dies or a call leaves extra processes running. Process memory is kept between calls, so only enable it for nodes you trust to keep no per-call data.
- Apps can run a bulk access check and read each file's effective access, combining folder, team, role and group rights.
- Apps receive webhook events when permissions or files change, so revoked access reaches them quickly.
- A one-call install bundle creates an app's nodes, workflow versions and scope together.
- Apps can register and share their own nodes; these capabilities are off until an admin turns them on.
- Runs started on behalf of a person carry that person's verified identity, which nodes can read.
- Apps can look up users and groups in their tenant's directory by subject or email.
- Apps can sign users in with a device login (the Keycloak device authorization grant), enabled per app.
- The LLM chat endpoint now requires authentication, and the LLM API adds embeddings and rerank routes.
- The knowledge-base vector store's data volume is encrypted at rest.
- Traffic between stacks and the API can use TLS on the internal network; it is off by default.
- Two different accounts never share a GPU card.
- The sandbox node image now includes git, so read-only git commands work inside sandbox nodes.

### Fixed

- Workflow export nodes no longer fail with an authorization error when run-time variables are passed into the workflow.
- Remote workers can now run export nodes without requiring the manager's Docker network.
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
    """Insert the 1.1.3 entry once; True when this call created it.

    Idempotent on slug (unique column) and on version: an admin-authored
    row already carrying version 1.1.3 counts as present. The check-then-
    insert serializes under a Postgres advisory transaction lock (same
    pattern as the other boot seeds) so the uvicorn boot workers cannot
    race into a slug UniqueViolation; the loser rolls back and logs one
    INFO line.
    """
    from sqlalchemy import text as _sa_text
    from sqlalchemy.exc import IntegrityError
    from models import ChangelogEntry

    ADVISORY_LOCK_ID = 0x7a8b5c00deadbee4  # noqa: E501
    db.execute(_sa_text("SELECT pg_advisory_xact_lock(:k)"), {"k": ADVISORY_LOCK_ID})
    existing = db.query(ChangelogEntry).filter(
        (ChangelogEntry.slug == SLUG) | (ChangelogEntry.version == VERSION)
    ).first()
    if existing is not None:
        logger.info("skip: 1.1.3 changelog row already present (id=%s)", existing.id)
        return False
    entry = ChangelogEntry(**entry_fields())
    db.add(entry)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        logger.info("skip: 1.1.3 changelog row lost insert race - already present")
        return False
    db.refresh(entry)
    logger.info("created: 1.1.3 changelog row id=%s slug=%s", entry.id, entry.slug)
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
