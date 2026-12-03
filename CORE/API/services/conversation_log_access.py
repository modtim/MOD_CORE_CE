"""BUILD-LOG-PROTECTION-113 [V:1.1.3] slices B + C — who may read the BODIES of
the recorded model conversations, and how every read is recorded.

The conversation log keeps full bodies (owner Tim 12-03 "Second") but sealed at
rest (services/log_protection.py). This module is the ONLY door to the plaintext:

  * CAPABILITY  — TENANT capability `read_conversation_bodies`
    (seed_capabilities.py; the catalogue stores (resource_type, name), so this
    is the repo's spelling of the brief's `conversation_log:read_bodies`).
    NOT implied by tenant admin: it is held only through an explicit grant
    (ResourcePermission, tenant-wide) to a NAMED user, a team or a role.
    Default: nobody. The platform-admin bypass does not exist in
    resource_permissions.check_resource_permission, so a platform admin holds
    it only in a tenant that granted it to them.
  * REASON      — mandatory, min 8 characters (422 at the route).
  * AUDIT       — an HMAC-chained PermissionAuditLog row for EVERY allowed
    read (CONVERSATION_BODIES_READ) and EVERY refusal
    (CONVERSATION_BODIES_READ_DENIED, with the cause). Metadata = ids, counts,
    reason, cause. Never body text.
  * MARKING GATE — the US-person attribute (paid marking store, optional_paid). FAILS CLOSED:
    in a tenant that enforces US-person access, a reader who is not a
    confirmed US person is refused every row that is not positively stamped
    `general` at record time. A row with no stamp (legacy / unreadable) and an
    unreadable enforcement switch both count as MARKED. This is deliberately
    the opposite of the file-content gate
    (assert_us_person_access in the marking store), which fails OPEN when the mark
    lookup errors so a marking hiccup cannot 500 a file read; a log of every
    prompt must not leak through the same hiccup.
  * TENANT PIN  — rows are always filtered by the reader's own tenant. There
    is no cross-tenant parameter, so a platform admin reaching for another
    tenant's text gets a 404/empty set, never a body.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException

import models
from services import conversation_recording as cr

logger = logging.getLogger(__name__)

CAPABILITY_NAME = "read_conversation_bodies"
MIN_REASON_CHARS = 8
MAX_REASON_CHARS = 500
_MAX_IDS_IN_AUDIT = 50


def normalize_reason(reason: Optional[str]) -> str:
    """The reader's stated reason, or a 422 when it is missing / too short."""
    text = (reason or "").strip()
    if len(text) < MIN_REASON_CHARS:
        raise HTTPException(
            status_code=422,
            detail=f"reason is required (at least {MIN_REASON_CHARS} characters)")
    return text[:MAX_REASON_CHARS]


def can_read_bodies(db, user) -> bool:
    """True only when `user` holds the explicit grant. Tenant admin is NOT
    enough; an error reading the grant is a refusal."""
    try:
        from resource_permissions import authorize
        return bool(authorize(db, user, models.ResourceType.TENANT,
                              CAPABILITY_NAME, None))
    except Exception:  # noqa: BLE001 - unreadable grant = no access
        logger.warning("conversation body capability check failed (denying)",
                       exc_info=True)
        return False


def _audit(db, action, user, ids: List[int], *, reason: str, cause: str,
           count: int, request=None) -> None:
    """One chained audit row. An audit failure on a DENIED read must not turn
    the refusal into a 500; on an ALLOWED read it must stop the read (no
    unaudited plaintext), so the caller treats it as fatal there."""
    from audit import log_permission_audit
    log_permission_audit(
        db, action=action, actor_user_id=user.id, tenant_id=user.tenant_id,
        resource_type="conversation",
        resource_id=(ids[0] if len(ids) == 1 else 0),
        metadata={"count": count, "reason": reason, "cause": cause,
                  "conversation_ids": ids[:_MAX_IDS_IN_AUDIT],
                  "ids_truncated": len(ids) > _MAX_IDS_IN_AUDIT},
        request=request)


def _audit_denied(db, user, ids, *, reason, cause, request=None) -> None:
    try:
        _audit(db, models.AuditAction.CONVERSATION_BODIES_READ_DENIED, user,
               ids, reason=reason, cause=cause, count=len(ids), request=request)
    except Exception:  # noqa: BLE001 - the refusal still stands
        logger.warning("conversation denial audit failed", exc_info=True)


def marking_refusal(db, user, rows) -> Optional[str]:
    """The cause string when the US-person gate refuses `user` any of `rows`,
    else None. FAIL CLOSED (see the module docstring).

    The marking store is a PAID-only module reached through `optional_paid`;
    where it is absent (Community Edition has no export-control feature)
    there is no US-person attribute to enforce and the gate passes. Where it
    is present, an unreadable switch or attribute REFUSES."""
    try:
        from utils.paid_import import optional_paid
        store = optional_paid("services.data_markings")
    except Exception:  # noqa: BLE001 - cannot tell whether it exists: enforce
        store = False
    if store is None:
        return None
    try:
        enforced = True if store is False else bool(store._us_person_enforced(db))
    except Exception:  # noqa: BLE001 - unreadable switch = enforced
        enforced = True
    if not enforced:
        return None
    try:
        if store is not False and store._is_us_person_by_id(
                db, getattr(user, "id", None)):
            return None
    except Exception:  # noqa: BLE001 - unreadable attribute = not a US person
        pass
    # A row stamped export_controlled is refused. A row with NO usable stamp
    # (legacy / unreadable / any value but `general`) is treated as marked when
    # the tenant uses export control, and when that cannot be determined.
    try:
        uses = bool(_tenant_uses_export_control(db, user))
    except Exception:  # noqa: BLE001 - cannot tell: assume it does
        uses = True
    for row in rows:
        cls = row.data_class or ""
        if cls == "general":
            continue
        if cls == "export_controlled" or uses:
            return "data_marking_requires_us_person"
    return None


def _tenant_uses_export_control(db, user) -> bool:
    from utils.paid_import import optional_paid
    from services import log_protection as _lp
    dc = optional_paid("services.data_classification")
    if dc is None:
        return False
    return _lp.tenant_uses_export_control(db, int(user.tenant_id), dc)


def _forbid(db, user, ids, *, reason, cause, request, status, detail):
    _audit_denied(db, user, ids, reason=reason, cause=cause, request=request)
    raise HTTPException(status_code=status, detail=detail)


def _gate(db, user, *, reason: Optional[str], request, kind: str) -> str:
    """Capability then reason, both audited on refusal. Returns the clean
    reason text. Runs BEFORE any row is selected or decrypted."""
    if not can_read_bodies(db, user):
        _forbid(db, user, [], reason=(reason or "").strip()[:MAX_REASON_CHARS],
                cause="missing_capability", request=request, status=403,
                detail=f"Reading conversation bodies needs the "
                       f"'{CAPABILITY_NAME}' capability, granted to you by a "
                       f"tenant admin")
    try:
        return normalize_reason(reason)
    except HTTPException:
        _audit_denied(db, user, [], reason=(reason or "").strip()[:MAX_REASON_CHARS],
                      cause="reason_required", request=request)
        raise


def _release(db, user, rows, *, reason: str, kind: str,
             request) -> List[Dict[str, Any]]:
    """Marking gate -> audit row -> decrypt. The audit row for an ALLOWED
    read is written BEFORE the first byte is opened, and a failure to write
    it aborts the read (no unaudited plaintext)."""
    ids = [r.id for r in rows]
    cause = marking_refusal(db, user, rows)
    if cause:
        _forbid(db, user, ids, reason=reason, cause=cause, request=request,
                status=403,
                detail="Blocked by data marking: this log carries export-"
                       "controlled content restricted to confirmed US persons "
                       "(a tenant admin sets the US-person attribute)")
    try:
        _audit(db, models.AuditAction.CONVERSATION_BODIES_READ, user, ids,
               reason=reason, cause=kind, count=len(ids), request=request)
    except Exception:  # noqa: BLE001
        logger.error("conversation body read audit failed; refusing the read",
                     exc_info=True)
        raise HTTPException(status_code=503,
                            detail="Audit unavailable: body read refused")
    out: List[Dict[str, Any]] = []
    for row in rows:
        view = cr._row_view(row)
        msgs, comp, ok = cr.open_bodies(db, row)
        view["messages"] = msgs
        view["completion"] = comp
        view["bodies_readable"] = bool(ok)
        out.append(view)
    return out


def read_one(db, user, conversation_id: int, *, reason: Optional[str],
             request=None) -> Dict[str, Any]:
    clean = _gate(db, user, reason=reason, request=request, kind="get")
    row = cr.get_row(db, tenant_id=int(user.tenant_id),
                     conversation_id=conversation_id)
    if row is None:
        _forbid(db, user, [int(conversation_id)], reason=clean,
                cause="not_found", request=request, status=404,
                detail="Conversation not found")
    return _release(db, user, [row], reason=clean, kind="get",
                    request=request)[0]


def read_list(db, user, *, reason: Optional[str], days: int = 30,
              model: Optional[str] = None, user_id: Optional[int] = None,
              limit: int = 50, cursor: Optional[int] = None,
              request=None) -> Dict[str, Any]:
    clean = _gate(db, user, reason=reason, request=request, kind="list")
    rows, nxt, days, _l = cr.list_rows(
        db, tenant_id=int(user.tenant_id), days=days, model=model,
        user_id=user_id, limit=limit, cursor=cursor)
    items = _release(db, user, rows, reason=clean, kind="list", request=request)
    return {"tenant_id": int(user.tenant_id), "days": days,
            "count": len(items), "next_cursor": nxt, "items": items}


EXPORT_MAX_ROWS = 1000


def read_export(db, user, *, reason: Optional[str], days: int = 30,
                model: Optional[str] = None, user_id: Optional[int] = None,
                request=None) -> Dict[str, Any]:
    """Bodies for one export file: newest-first, at most EXPORT_MAX_ROWS (the
    response says `truncated` rather than silently clipping)."""
    clean = _gate(db, user, reason=reason, request=request, kind="export")
    rows, nxt, days, _l = cr.list_rows(
        db, tenant_id=int(user.tenant_id), days=days, model=model,
        user_id=user_id, limit=EXPORT_MAX_ROWS, max_limit=EXPORT_MAX_ROWS)
    items = _release(db, user, rows, reason=clean, kind="export",
                     request=request)
    return {"tenant_id": int(user.tenant_id), "days": days,
            "count": len(items), "truncated": nxt is not None, "items": items}


# ---------------------------------------------------------------------------
# Conversation-reader grants. The generic grant route (POST /resource-permissions)
# needs a TENANT `manage_permissions` capability that the catalogue does not
# define, so a tenant admin cannot name a reader through it. These helpers write
# the SAME ResourcePermission rows (tenant-wide, TENANT type) the authorize()
# chokepoint reads, and audit every grant / revoke.
# ---------------------------------------------------------------------------

def _capability_row(db):
    return (db.query(models.Capability)
            .filter(models.Capability.resource_type == models.ResourceType.TENANT)
            .filter(models.Capability.name == CAPABILITY_NAME).first())


def _grants(db, tenant_id: int, user_id: Optional[int] = None):
    cap = _capability_row(db)
    if cap is None:
        return []
    q = (db.query(models.ResourcePermission)
         .filter(models.ResourcePermission.tenant_id == int(tenant_id))
         .filter(models.ResourcePermission.capability_id == cap.id)
         .filter(models.ResourcePermission.resource_type == models.ResourceType.TENANT)
         .filter(models.ResourcePermission.resource_id.is_(None))
         .filter(models.ResourcePermission.is_active == True)  # noqa: E712
         .filter(models.ResourcePermission.revoked_at.is_(None))
         .filter(models.ResourcePermission.user_id.isnot(None)))
    if user_id is not None:
        q = q.filter(models.ResourcePermission.user_id == int(user_id))
    return q.all()


def list_readers(db, tenant_id: int) -> Dict[str, Any]:
    perms = _grants(db, tenant_id)
    return {"tenant_id": int(tenant_id), "capability": CAPABILITY_NAME,
            "readers": [{"user_id": p.user_id,
                         "granted_by_user_id": p.granted_by_user_id,
                         "expires_at": p.expires_at.isoformat() if p.expires_at else None}
                        for p in perms]}


def _target_user(db, tenant_id: int, user_id: int):
    return (db.query(models.User).filter(models.User.id == int(user_id))
            .filter(models.User.tenant_id == int(tenant_id)).first())


def grant_reader(db, admin, user_id: int, *, request=None) -> Dict[str, Any]:
    target = _target_user(db, admin.tenant_id, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found in this tenant")
    # FIX-CHATLOG-ADMIN-IMPLIES-113 (F2): every body route is tenant-admin gated,
    # so a grant to anyone else would return 201 and open nothing. Refuse it
    # clearly instead of pretending; this does not widen who can read.
    if getattr(target, "parent_user_id", None) is not None:
        raise HTTPException(
            status_code=409,
            detail="the reader must be a tenant admin of this organization")
    if _capability_row(db) is None:
        raise HTTPException(status_code=503,
                            detail="Capability catalogue not seeded yet")
    already = bool(_grants(db, admin.tenant_id, user_id))
    if not already:
        from resource_permissions import grant_resource_permission
        grant_resource_permission(
            db, int(admin.tenant_id), int(user_id), models.ResourceType.TENANT,
            CAPABILITY_NAME, None, granted_by_user_id=admin.id)
        db.commit()
    from audit import log_permission_audit
    log_permission_audit(
        db, action=models.AuditAction.CONVERSATION_READER_GRANTED,
        actor_user_id=admin.id, tenant_id=admin.tenant_id,
        resource_type="conversation", resource_id=0,
        target_user_id=int(user_id),
        metadata={"capability": CAPABILITY_NAME, "already_granted": already},
        request=request)
    return {"user_id": int(user_id), "granted": True, "already_granted": already}


def revoke_reader(db, admin, user_id: int, *, request=None) -> Dict[str, Any]:
    perms = _grants(db, admin.tenant_id, user_id)
    if not perms:
        raise HTTPException(status_code=404, detail="User is not a conversation reader")
    from crud.capabilities import revoke_resource_permission
    for p in perms:
        revoke_resource_permission(db, p)
    from audit import log_permission_audit
    log_permission_audit(
        db, action=models.AuditAction.CONVERSATION_READER_REVOKED,
        actor_user_id=admin.id, tenant_id=admin.tenant_id,
        resource_type="conversation", resource_id=0,
        target_user_id=int(user_id),
        metadata={"capability": CAPABILITY_NAME, "revoked": len(perms)},
        request=request)
    return {"user_id": int(user_id), "revoked": len(perms)}
