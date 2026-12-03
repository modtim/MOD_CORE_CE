# API/services/outbound_webhooks.py

"""Outbound webhook delivery (HMAC-signed).

Fans workflow lifecycle events out to tenant-configured `WebhookEndpoint`
subscriptions. Delivery is best-effort and strictly non-fatal: a failure to
reach a subscriber must never break the workflow completion path that invokes
it. Each request body is signed with the endpoint's `signing_secret` using
HMAC-SHA256 so subscribers can verify authenticity.

Prior to this module the `WebhookEndpoint` CRUD surface existed but nothing
ever fired it — the "wired-but-not-firing" gap.
"""

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import socket
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urlparse

import models

logger = logging.getLogger(__name__)

SIGNATURE_HEADER = "X-MOD-Signature"
EVENT_HEADER = "X-MOD-Event"
_DELIVERY_TIMEOUT_SECONDS = 5

# Workflow lifecycle event names.
EVENT_WORKFLOW_COMPLETED = "workflow.completed"
_STATUS_TO_EVENT = {
    "success": "workflow.succeeded",
    "succeeded": "workflow.succeeded",
    "completed": "workflow.succeeded",
    "failed": "workflow.failed",
    "canceled": "workflow.canceled",
    "cancelled": "workflow.canceled",
}

# 12-01.DOROTHY-3 — permission + file-change events. An app that keeps its own
# index of the files a user may read goes stale the moment MOD shares or
# revokes access, so every share/revocation/update and every file delete/restore
# also fires a signed delivery to the tenant's subscribed endpoints. The
# generic event (`access.changed` / `file.changed`) is what an app subscribes
# to when it wants all of them; the specific event names let a subscriber
# pick only revocations.
EVENT_ACCESS_CHANGED = "access.changed"
EVENT_ACCESS_GRANTED = "access.granted"
EVENT_ACCESS_REVOKED = "access.revoked"
EVENT_ACCESS_UPDATED = "access.updated"
EVENT_FILE_CHANGED = "file.changed"
EVENT_FILE_CREATED = "file.created"
EVENT_FILE_UPDATED = "file.updated"
EVENT_FILE_DELETED = "file.deleted"
EVENT_FILE_RESTORED = "file.restored"

# Message-size bound ONLY: a bulk share of 500 folders to 50 grantees would
# otherwise ship one 25 000-row body. A big batch is SPLIT into several events
# (never dropped), so a subscriber still learns about every row; `batch_index`
# / `batch_count` let it tell where in the batch a slice sits.
_EVENT_ROWS_PER_POST = 500


def dispatch_access_event(
    db,
    tenant_id: int,
    primary_event: str,
    changes: List[Dict[str, Any]],
) -> int:
    """Fire signed `access.*` / `file.*` events for a batch of changes.

    `changes` rows are ``{"resource_type": "cog"|"workflow", "resource_id":
    int, "target_user_id": int|None, "permission_id": int|None}`` — ids only.
    Never names, never paths, never the reason a grant was refused: a subscriber
    that is not allowed to see a file must not learn its name or why it was
    denied from the webhook body (same rule as the DOROTHY-1 access-check
    response).

    One POST per subscribed endpoint per 500-row slice (not one per row), so a
    bulk revoke of 300 grants is a single call an app can apply to its index
    atomically. Returns the number of endpoint deliveries attempted.
    """
    if not changes:
        return 0
    candidate_events = [
        EVENT_ACCESS_CHANGED if primary_event.startswith("access.")
        else EVENT_FILE_CHANGED,
        primary_event,
    ]
    attempted = 0
    total = (len(changes) + _EVENT_ROWS_PER_POST - 1) // _EVENT_ROWS_PER_POST
    for i in range(total):
        rows = changes[i * _EVENT_ROWS_PER_POST:(i + 1) * _EVENT_ROWS_PER_POST]
        payload = {
            "change_type": primary_event,
            "count": len(rows),
            "batch_index": i,
            "batch_count": total,
            "changes": rows,
        }
        attempted += dispatch_event(
            db, tenant_id, candidate_events, primary_event, payload,
        )
    return attempted


def dispatch_access_event_background(
    tenant_id: int,
    primary_event: str,
    changes: List[Dict[str, Any]],
) -> None:
    """Schedule an access/file event on a daemon thread with its own session.

    Same fire-and-forget contract as `dispatch_workflow_completion_background`:
    the caller is usually mid-request holding a session that has ALREADY
    committed the grant (permissions_router_service / bulk_permissions_service
    commit before their audit row), so it must not be pinned through an
    outbound HTTP round-trip, and a webhook failure must never surface to a
    share/revoke/delete that already succeeded.
    """

    def _run() -> None:
        try:
            db = _default_session_factory()
        except Exception:
            logger.exception(
                "outbound webhook: background session creation failed "
                "(event=%s tenant=%s)", primary_event, tenant_id,
            )
            return
        try:
            dispatch_access_event(
                db=db,
                tenant_id=tenant_id,
                primary_event=primary_event,
                changes=changes,
            )
        except Exception:
            logger.exception(
                "outbound webhook: access/file dispatch failed (event=%s "
                "tenant=%s)", primary_event, tenant_id,
            )
        finally:
            db.close()

    threading.Thread(
        target=_run,
        name=f"outbound-webhook-{primary_event}-{tenant_id}",
        daemon=True,
    ).start()


def _delivery_url_refusal(url: str) -> Optional[str]:
    """Return a reason string if `url` must NOT be delivered to (SSRF guard),
    else None.

    Webhook endpoints are tenant-controlled and the API container is the
    client, so a tenant could otherwise point a webhook at internal services
    (vault, keycloak, the API itself). We therefore require https and refuse
    hosts that resolve to private/loopback/link-local/reserved/multicast
    addresses (logic mirrors services/triggers/streaming.py).

    On-prem deployments legitimately target internal hosts, so when
    `DEPLOYMENT_MODE=onprem` or `OUTBOUND_WEBHOOK_ALLOW_PRIVATE=true` the
    IP-resolve check is skipped. The https requirement is still enforced
    unless `OUTBOUND_WEBHOOK_ALLOW_PRIVATE=true` (an on-prem customer may
    target an internal http host).
    """
    onprem = os.getenv("DEPLOYMENT_MODE", "").lower() == "onprem"
    allow_flag = os.getenv("OUTBOUND_WEBHOOK_ALLOW_PRIVATE", "false").lower() == "true"
    allow_private = onprem or allow_flag

    try:
        parsed = urlparse(url)
    except Exception as e:  # noqa: BLE001 — malformed → refuse
        return f"unparseable url: {e}"

    # https is always required, except when the allow-flag is set (on-prem
    # customers may legitimately target internal http hosts too).
    if parsed.scheme != "https" and not allow_flag:
        return "must use https"
    if not parsed.hostname:
        return "no host"

    if allow_private:
        return None

    try:
        for _fam, _types, _proto, _canon, sockaddr in socket.getaddrinfo(
            parsed.hostname, None
        ):
            ip = ipaddress.ip_address(sockaddr[0])
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_reserved
                or ip.is_multicast
            ):
                return (
                    f"{parsed.hostname} resolves to a private/loopback address ({ip})"
                )
    except Exception as e:  # noqa: BLE001 — unresolvable → refuse
        return f"could not resolve host: {e}"
    return None


def sign_payload(secret: str, body: bytes) -> str:
    """Compute the `X-MOD-Signature` value for a raw request body.

    Format: ``sha256=<hex>`` — HMAC-SHA256 of the exact bytes sent, keyed by
    the endpoint's signing secret. Subscribers recompute this over the raw
    body they receive and compare in constant time.
    """
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _serialize(primary_event: str, payload: dict) -> bytes:
    envelope = {
        "event": primary_event,
        "data": payload,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    # Deterministic bytes so the signature is reproducible/verifiable.
    return json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")


def dispatch_event(
    db,
    tenant_id: int,
    candidate_events: Iterable[str],
    primary_event: str,
    payload: dict,
) -> int:
    """Deliver `primary_event` to every active endpoint in `tenant_id` that is
    subscribed to any of `candidate_events` (or the wildcard ``*``).

    Returns the number of endpoints an HTTP POST was attempted for. Fully
    non-fatal: all DB and network errors are swallowed and logged.
    """
    candidates = set(candidate_events)
    try:
        endpoints: List[models.WebhookEndpoint] = (
            db.query(models.WebhookEndpoint)
            .filter(
                models.WebhookEndpoint.tenant_id == tenant_id,
                models.WebhookEndpoint.is_active == True,  # noqa: E712
            )
            .all()
        )
    except Exception:
        logger.exception("outbound webhook: endpoint lookup failed (tenant=%s)", tenant_id)
        return 0

    from utils import safe_http

    body = _serialize(primary_event, payload)
    attempted = 0
    for ep in endpoints:
        subs = set(ep.subscribed_events or [])
        if "*" not in subs and not (subs & candidates):
            continue
        headers = {
            "Content-Type": "application/json",
            EVENT_HEADER: primary_event,
            SIGNATURE_HEADER: sign_payload(ep.signing_secret, body),
        }
        refusal = _delivery_url_refusal(ep.url)
        if refusal:
            # SSRF guard — skip this endpoint. Log the endpoint id only,
            # never the URL (it may carry tokens/query secrets).
            logger.warning(
                "outbound webhook: refusing delivery to endpoint id=%s: %s",
                ep.id,
                refusal,
            )
            continue
        # GSEC FX.161.p1b — a destination that drifted outside the tenant's
        # output allowlist since the endpoint was configured is skipped
        # (never raises into the completion path); check_destination
        # already wrote the audit row before raising.
        try:
            from fastapi import HTTPException as _HTTPException
            # FX.162.p5 — CE carve: no DLP output allowlist -> no restriction.
            from utils.paid_import import optional_paid
            _dlp = optional_paid("services.dlp_output_allowlist")
            if _dlp is not None:
                _dlp.check_destination(
                    db, tenant_id, ep.url, kind="outbound_webhook",
                )
        except _HTTPException:
            logger.warning(
                "outbound webhook: refusing delivery to endpoint id=%s: "
                "destination not in tenant output allowlist", ep.id,
            )
            continue
        attempted += 1
        try:
            # The _delivery_url_refusal pre-check above is the authoritative
            # SSRF gate for this site and honours on-prem parity: in
            # on-prem/allow-private mode a private-resolving host legitimately
            # delivers. Only in that mode do we hand safe_http the already-
            # vetted host (per-URL allowlist) so its own address check does not
            # double-refuse the on-prem target. In SaaS mode no allowlist is
            # passed, so safe_http still refuses any private target that slips
            # past the pre-check (e.g. DNS drift between the two lookups).
            _allow_private = (
                os.getenv("DEPLOYMENT_MODE", "").lower() == "onprem"
                or os.getenv("OUTBOUND_WEBHOOK_ALLOW_PRIVATE", "false").lower() == "true"
            )
            _host = urlparse(ep.url).hostname if _allow_private else None
            safe_http.post(
                ep.url,
                data=body,
                headers=headers,
                _ssrf_allowlist=[_host] if _host else None,
                _ssrf_connect_timeout=_DELIVERY_TIMEOUT_SECONDS,
                _ssrf_read_timeout=_DELIVERY_TIMEOUT_SECONDS,
                tenant_id=tenant_id,
            )
        except safe_http.SsrfBlocked:
            logger.warning(
                "outbound webhook: delivery to endpoint id=%s refused by SSRF guard",
                ep.id,
            )
        except Exception:
            logger.exception("outbound webhook: delivery to endpoint id=%s failed", ep.id)
    return attempted


def dispatch_workflow_completion(
    db, tenant_id: int, workflow_run_id: int, status_str: str
) -> int:
    """Fire the workflow-completion webhook fan-out for a terminal run.

    Endpoints subscribed to the generic ``workflow.completed`` event OR the
    status-specific event (``workflow.succeeded`` / ``workflow.failed`` /
    ``workflow.canceled``) each receive exactly one signed delivery.
    """
    specific = _STATUS_TO_EVENT.get((status_str or "").lower())
    candidate_events = [EVENT_WORKFLOW_COMPLETED] + ([specific] if specific else [])
    primary_event = specific or EVENT_WORKFLOW_COMPLETED
    payload = {"workflow_run_id": workflow_run_id, "status": status_str}
    return dispatch_event(db, tenant_id, candidate_events, primary_event, payload)


def _default_session_factory():
    """Create the DB session the background delivery thread uses.

    A plain module-level function (not inlined) so tests can monkeypatch it
    to bind onto the test harness's own connection — `database.SessionLocal`
    requires `database.initialize()`, which the test app never calls.
    """
    from database import SessionLocal

    return SessionLocal()


def dispatch_workflow_completion_background(
    tenant_id: int, workflow_run_id: int, status_str: str
) -> None:
    """Schedule `dispatch_workflow_completion` on a daemon thread with its own
    DB session, so the caller (typically a finalize path holding a DB session
    mid-request) never blocks on outbound network I/O and never pins its
    connection through an HTTP round-trip.

    Fire-and-forget: exceptions (session creation, lookup, delivery) are all
    swallowed and logged inside the thread — this must never surface to, or
    affect, the caller.
    """

    def _run() -> None:
        try:
            db = _default_session_factory()
        except Exception:
            logger.exception(
                "outbound webhook: background session creation failed (run=%s)",
                workflow_run_id,
            )
            return
        try:
            dispatch_workflow_completion(
                db=db,
                tenant_id=tenant_id,
                workflow_run_id=workflow_run_id,
                status_str=status_str,
            )
        except Exception:
            logger.exception(
                "outbound webhook: background dispatch failed (run=%s)",
                workflow_run_id,
            )
        finally:
            db.close()

    threading.Thread(
        target=_run,
        name=f"outbound-webhook-{workflow_run_id}",
        daemon=True,
    ).start()
