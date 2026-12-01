"""workflow-agentic-execution-loop §wizard-test-run-dispatch — cleanup
service for sandboxed test-run artifacts.

The agentic loop dispatches test-runs whose outputs land under
`tenant-{id}-files/_wizard_test_runs/{wizard_session_id}/{iteration_n}/`.
Per the spec, these MUST be deleted on the earlier of:

  (a) wizard session close (user dismisses panel or starts new session)
  (b) TTL expiry (default 24h since the latest iteration completed)

Two entry points:

  delete_session_prefix(session_id, tenant_id) — synchronous cleanup
      for the session-close path. Called by support_chat session-close
      handlers + by /support/workflow-wizard/session/{id} DELETE.

  sweep_expired_test_runs(db) — daily APScheduler sweep that removes
      prefixes whose latest iteration is older than the configured TTL.
      Idempotent — re-running on the same set is a no-op.

Both delegate to MinIO's `delete_folder` which lists + removes every
object under the prefix. Failures log but never crash the caller — the
worst case is a few KB of unreferenced sandbox artifacts in the bucket,
not a user-visible failure.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# Default TTL for sandbox prefixes after the latest iteration completes.
# Overridable via env. Spec default 24h.
DEFAULT_TTL_HOURS = int(os.getenv("WIZARD_TEST_RUN_TTL_HOURS", "24"))


def delete_session_prefix(
    wizard_session_id: str,
    tenant_id: int,
) -> bool:
    """Delete the entire `_wizard_test_runs/{wizard_session_id}/` prefix
    for the tenant. Returns True on success (or no-op if nothing to
    delete); logs + returns False on MinIO error.

    Safe to call multiple times — subsequent calls are no-ops once the
    prefix is empty.
    """
    if not wizard_session_id or not tenant_id:
        return False

    try:
        from utils.minio_client import MinioClient
        client = MinioClient(tenant_id=tenant_id)
        prefix = f"_wizard_test_runs/{wizard_session_id}/"
        result = client.delete_folder(prefix)
        if result:
            logger.info(
                "wizard test-run cleanup: deleted prefix %s for tenant %d",
                prefix, tenant_id,
            )
        return result
    except Exception as e:  # pragma: no cover — best-effort cleanup
        logger.warning(
            "wizard test-run cleanup failed for session %s tenant %d: %s",
            wizard_session_id, tenant_id, e,
        )
        return False


def sweep_expired_test_runs(db: Session) -> int:
    """Daily sweep removing sandbox prefixes whose most-recent iteration
    is older than the configured TTL. Returns the number of sessions
    cleaned up.

    Reads wizard_test_runs rows grouped by wizard_session_id. For each
    session whose MAX(created_at) < now - TTL_HOURS, delete the MinIO
    prefix scoped to that session's tenant.
    """
    import models
    from sqlalchemy import func

    cutoff = datetime.now(timezone.utc) - timedelta(hours=DEFAULT_TTL_HOURS)

    # Find sessions whose latest iteration is past the TTL. JOIN to the
    # support_chat_sessions table to pull the tenant id, which the
    # MinioClient needs to scope to the right bucket.
    candidates = (
        db.query(
            models.SupportChatSession.id,
            models.SupportChatSession.tenant_id,
            func.max(models.WizardTestRun.created_at).label("latest_iter"),
        )
        .join(
            models.WizardTestRun,
            models.WizardTestRun.wizard_session_id == models.SupportChatSession.id,
        )
        .group_by(
            models.SupportChatSession.id,
            models.SupportChatSession.tenant_id,
        )
        .having(func.max(models.WizardTestRun.created_at) < cutoff)
        .all()
    )

    cleaned = 0
    for session_id, tenant_id, latest_iter in candidates:
        if tenant_id is None:
            continue
        if delete_session_prefix(session_id, tenant_id):
            cleaned += 1

    if cleaned:
        logger.info(
            "wizard test-run sweep: cleaned %d expired session prefix(es) "
            "(TTL=%dh, cutoff=%s)",
            cleaned, DEFAULT_TTL_HOURS, cutoff.isoformat(),
        )
    return cleaned
