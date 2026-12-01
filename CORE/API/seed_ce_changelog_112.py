#!/usr/bin/env python3
"""CE-CHANGELOG-112-SEED - CE: land the 1.1.2 What's New row on a fresh CE boot.

A fresh CE install has no ChangelogEntry rows, so the What's New page and
GET /v1/changelog show nothing until an admin authors notes. The 1.1.2
release text is owner-approved and lives in the CE overlay CHANGELOG.md
(shipped verbatim at the extract root); this module embeds that 1.1.2
section so a CE boot lands it as a published user_facing row. Idempotent:
skips when a row with the entry's slug or version already exists, so an
admin-authored 1.1.2 note or a second boot never duplicates it.

CE-only: main.py gates the startup call on is_ce_edition(); paid trees
keep their admin-authored feed and their original wording, untouched.

Usage (from inside my_fastapi_app):
  docker exec my_fastapi_app python -m seed_ce_changelog_112

Usage (host, with TEST_DATABASE_URL or DATABASE_URL set):
  python -m seed_ce_changelog_112
"""
from __future__ import annotations

import logging
import sys
from datetime import datetime, timezone

from utils.log_config import configure_logging
configure_logging()
logger = logging.getLogger("seed_ce_changelog_112")

SLUG = "whats-new-in-1-1-2"
VERSION = "1.1.2"
TITLE = "What's New in 1.1.2"
SUMMARY = (
    "Fix release over 1.1.0: the 1.1.2 fixes ship under this number, the "
    "brokered-git and on-behalf-of routes stay off for every stack until it "
    "is opted in, and one version number now covers every component."
)
TAGS = ["release", "whats-new"]
PUBLISHED_AT = datetime(2026, 12, 1, tzinfo=timezone.utc)

BODY = """
Fix release over 1.1.0, plus the brokered-git and on-behalf-of routes, which are
present but off for every stack until it is opted in. The 1.1.1 content ships
under this number.

### 1.1.2 additions

- Every node task now records its outputs, and a node set to grouped mode runs one task per group instead of one per input file.
- Three views: User, DevOps and SysAdmin. Pick yours in Settings, on the new View tab. A view only hides items; it never removes access. The default is User for everybody, and each person's choice is their own.
- You can always read your own run results and logs, including when you only have permission to run the workflow.
- RAG Input and RAG Export nodes are now available in the Workflow Builder.
- The knowledge base works out of the box: the install now includes its vector store (Qdrant), and its key is created on first run.
- The run view shows the result of a Stack Service Call node.
- The sign-in page now says that too many wrong passwords locks sign-in for 15 minutes, and what to do about it.

### Added

- Brokered git credentials: a persistent stack can hold its own git credential, and the API gained a smart-HTTP git proxy, a token mint, a push check and a merge endpoint, plus per-stack git-policy endpoints. A stack's git policy is default deny, so nothing is reachable for a stack until a tenant admin opts that stack in and sets a policy.
- Git runs in their own container: a git-gate sidecar service holds only git and a small HTTP service, reachable only from inside the install over an internal-only network, and authenticated by a key file. The API image itself carries no git.
- Runs on behalf of a person: a persistent stack can start a workflow run as one of its callers, and each stack can carry a caller-identity configuration with a mandatory, non-empty allowlist of the workflows a caller may run. Off until a stack opts in.
- Platform settings gained the stacks-group controls for the above: on/off, rate and size limits, upstream and gate addresses, source-network check, and quarantine mode.
- A reference copy of the git credential helper and its gitconfig snippet ships in the API docs, so a tenant can wire a stack's git client to the broker.
- A tunable check of Docker's address pools against your LAN: `scripts/check-docker-pools.sh` reports which subnets are taken, how many slots are still free, and prints the `default-address-pools` JSON to merge. Tunables: `MOD_LAN_RANGES` (your LAN ranges, for those reachable only through a router), `MOD_DOCKER_POOL_BASE` (the base to suggest), `MOD_SKIP_DOCKER_POOL_CHECK` (set to 1 to skip the block in the install output).

- Keep-warm containers (off by default): a node can opt in to keep its container running between calls. The measured saving is about 0.15 s for a trivial node and about 3 s for heavy start-up nodes.
  To turn it on, set the node's warm_policy flag and have a tenant admin switch on worker.warm_pool_enabled.

### Changed

- One version number now covers every component: the API, Dashboard, Worker, docs and Helm chart all read v1.1.2.
- Compose image tags now default to `latest`; a release install still pins images through `CE_IMAGE_TAG`.
- The seed stack's model-call node names its outputs `response.txt` and `result.json` (with a JSON schema) instead of one `output.txt`.
- The Apps page reads the edge setting only where a platform admin can see it, so no red error line appears for other signed-in users.

### Fixed

- Command-line sign-in (`mod-cli`) works on Keycloak 26.3: the server now keeps the sign-in proof key for the device flow, so no client change is needed.
- A run's progress counter no longer stalls below 100% when some nodes finish inside the API; the run shows "Done" with every node counted.
- The Logs tab, the message-bus trigger dialog and the docs no longer mention Redis settings that do not apply to the Community Edition.
- The Dashboard file preview panel now appears right away instead of waiting for a capability check that could hold the view back.
- The alert-rate setting is hidden in the Community Edition.
- The node output cache now matches earlier work on every input file, not just the first one, and a cache hit replays all of the matched run's outputs (each with its name and position) instead of only the first; two identical output files from one task are kept as separate records.
- A saved workflow step that does not record its batch mode now follows the mode set on the node's definition, and cost estimates use the same rule, so grouped and per-file nodes behave as defined.
- A stack call whose upstream aborted now returns a server error instead of an empty success, so a truncated reply is never read as a complete one.
- A failed run now reports why: its status carries a redacted `error_message` (up to 500 characters).
- The Logs tab no longer re-asks for the priority of a workflow that has been deleted; one lookup per dead row per session, then it stops.
- The Dashboard no longer tries to load a manifest that only exists in the paid tree, so no missing-file line appears in the browser console.
- Run previews and the run detail page no longer fail with a server error for runs that call a stack, and signed-in users can download run outputs and assets again after a routing change had refused them.

### Security

- A Bearer API key now acts as its owner and applies the same external-user check as other sign-ins.
- File content routes now enforce the file's permission, so a signed-in user can no longer read file content they are not allowed to see.
- The git-gate sidecar sits on an internal-only network (no external egress, no published port, reachable only by container name), keeps its key in a file owned by uid 10001 with mode 0400, and runs read-only with no capabilities; the API image carries no git, so no other container in the install can run it.

### Known limits

The git routes ship in 1.1.2 and are off for every stack until a tenant admin opts
that stack in and sets a policy; the limits below apply to a stack that has
enabled its git policy.

- Merge evidence names a stack, a repository alias and the current branch head,
  not a person: the merge endpoint accepts the author-check evidence of any
  successful push to the same stack, repository and commit. Attributing a merge
  to the person who pushed the commit is the caller's responsibility; the merge
  audit row records who requested the merge.
- The source-network check on brokered git calls ships in audit mode: it records
  where each request comes from and refuses none. It only starts refusing a
  call that did not arrive from a stack-class source once the
  `stacks.git.source_check` setting is switched to enforce.
- The push author check is on by default, but a platform admin can switch it
  off (`stacks.git.quarantine_mode` = off), which skips the author check for
  every push on that install.
- A push that only deletes refs carries no commit to check, so it never reaches
  the author check; deletes are refused by the repository policy unless the
  admin sets `allow_delete` for that repository.

### Upgrade notes

- Upgrading from 1.1.0: the install now declares a git-gate service and a key file, so `scripts/first-run-secrets.sh` must be re-run once as root before `docker compose up`; without it compose refuses to start. The key lives at `/var/lib/mod/git-gate-key`, owned by uid 10001, mode 0400, and its value is never printed and never written to `.env`.
- The install guide gained a section on Docker address pools and your LAN, including `scripts/check-docker-pools.sh` and its tunables, for hosts where Docker's default pools touch a LAN range.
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
    """Insert the 1.1.2 entry once; True when this call created it.

    Idempotent on slug (unique column) and on version: an admin-authored
    row already carrying version 1.1.2 counts as present. The check-then-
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
        logger.info("skip: 1.1.2 changelog row already present (id=%s)", existing.id)
        return False
    entry = ChangelogEntry(**entry_fields())
    db.add(entry)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        logger.info("skip: 1.1.2 changelog row lost insert race - already present")
        return False
    db.refresh(entry)
    logger.info("created: 1.1.2 changelog row id=%s slug=%s", entry.id, entry.slug)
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
