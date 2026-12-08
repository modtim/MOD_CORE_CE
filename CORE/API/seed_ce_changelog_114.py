#!/usr/bin/env python3
"""CE-CHANGELOG-114-SEED - CE: land the 1.1.4 What's New row on a fresh CE boot.

A fresh CE install has no ChangelogEntry rows, so the What's New page and
GET /v1/changelog show nothing until an admin authors notes. The 1.1.4
release text is owner-approved and lives in the CE overlay CHANGELOG.md
(shipped verbatim at the extract root); this module embeds that 1.1.4
section so a CE boot lands it as a published user_facing row. Idempotent:
skips when a row with the entry's slug or version already exists, so an
admin-authored 1.1.4 note or a second boot never duplicates it.

CE-only: main.py gates the startup call on is_ce_edition(); paid trees
keep their admin-authored feed and their original wording, untouched.

Usage (from inside my_fastapi_app):
  docker exec my_fastapi_app python -m seed_ce_changelog_114

Usage (host, with TEST_DATABASE_URL or DATABASE_URL set):
  python -m seed_ce_changelog_114
"""
from __future__ import annotations

import logging
import sys
from datetime import datetime, timezone

from utils.log_config import configure_logging
configure_logging()
logger = logging.getLogger("seed_ce_changelog_114")

SLUG = "whats-new-in-1-1-4"
VERSION = "1.1.4"
TITLE = "What's New in 1.1.4"
SUMMARY = (
    "One app can send several services of a stack to path prefixes; saving an "
    "app or a stack's compose file now checks its target; the node builder "
    "works on a fresh install; the worker can report leftover Docker volumes; "
    "and several model-route, keep-warm and upgrade problems are fixed."
)
TAGS = ["release", "whats-new"]
PUBLISHED_AT = datetime(2026, 12, 7, tzinfo=timezone.utc)

BODY = """
### Added

- An app can send several services of one stack to path prefixes under one address (for example `/api` to one service and `/` to another). The Register App form has an "Add more services (advanced)" link for this, and the one-service form works as before. In this edition the addresses are stored but not served, because the app edge is not part of it.
- Saving an app now checks its target: an unknown service name is refused with the list of real services, and an undeclared port or a service with no published port gives a warning on the app.
- Saving a stack's compose file now checks the apps that point at it. A save that renames or removes a service an app uses is refused and names those apps, instead of failing later when the app is opened. To save anyway, add `force_app_retarget=true`; those apps then fail until you point them at a service that exists.
- Calls to a stack can use WebSocket, including stacks that run on remote workers.
- The worker's disk cleanup can also find leftover anonymous Docker volumes (64-character names that nothing uses and that are older than 24 hours). It only reports the count and size by default; turn on `worker.cleanup_reclaim` to let it remove them. Named, compose, stack and keep-labelled volumes are never touched.
- Embeddings and rerank routes accept the answer shape that vLLM returns as well as the TEI shape.
- Worker updates are now signed by your own install. The first time the manager starts it makes its own update-signing key pair (the private half stays in OpenBao and only the embedded worker uses it), signs the worker binary, and serves the public key at `GET /v1/release/pubkey`. Each remote worker pins the first key it is offered and checks every self-update against it. Existing installs get the key after the OpenBao policies are re-applied (the init step does this on upgrade). Signed key rotation over the heartbeat arrives in 1.1.5.

### Changed

- An app with no app edge no longer shows a green "active" status. It shows "App routing needs the app edge, which is not part of this edition; this address is not served."
- When a stack runs several models, a model route now picks the service that serves the model you asked for instead of the first service.
- An upgrade that keeps an old `.env` now adds the public API address (`MOD_PUBLIC_API_URL`), so `/.well-known/mod-configuration` reports a web address after the upgrade too.
- A model that is bound to the node builder but asleep now counts as configured, so a fresh install no longer stops script, git and Dockerfile builds with "wizard_llm_not_configured". The message now offers two actions: use a model on one of your stacks, or use your own endpoint or cloud key.

### Fixed

- Two machines of the same hardware type no longer overwrite each other's GPU card id, which made about one stack deploy in seven fail with "unknown device".
- Keep-warm: a run that arrives just after the idle window no longer makes the next runs cold for two minutes, and a full warm pool is handled as a normal limit rather than a failure.
- Keep-warm: the warm pool folder is now writable by images whose data folder belongs to a non-root user, so those images are reused instead of being discarded after every call.
- Merge requests created through the git broker now use the branch name (Gitea refuses a commit id there), and only "no commits between" is reported as nothing to merge; other errors show a clear message.
- A route on a prefix such as `/api` now also answers the bare `/api` address instead of falling through to the root route.
- `/.well-known/mod-configuration` reported the old version number; it now reports 1.1.4.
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
    """Insert the 1.1.4 entry once; True when this call created it.

    Idempotent on slug (unique column) and on version: an admin-authored
    row already carrying version 1.1.4 counts as present. The check-then-
    insert serializes under a Postgres advisory transaction lock (same
    pattern as the other boot seeds) so the uvicorn boot workers cannot
    race into a slug UniqueViolation; the loser rolls back and logs one
    INFO line.
    """
    from sqlalchemy import text as _sa_text
    from sqlalchemy.exc import IntegrityError
    from models import ChangelogEntry

    ADVISORY_LOCK_ID = 0x7a8b5c00deadbee5  # noqa: E501
    db.execute(_sa_text("SELECT pg_advisory_xact_lock(:k)"), {"k": ADVISORY_LOCK_ID})
    existing = db.query(ChangelogEntry).filter(
        (ChangelogEntry.slug == SLUG) | (ChangelogEntry.version == VERSION)
    ).first()
    if existing is not None:
        logger.info("skip: 1.1.4 changelog row already present (id=%s)", existing.id)
        return False
    entry = ChangelogEntry(**entry_fields())
    db.add(entry)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        logger.info("skip: 1.1.4 changelog row lost insert race - already present")
        return False
    db.refresh(entry)
    logger.info("created: 1.1.4 changelog row id=%s slug=%s", entry.id, entry.slug)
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
