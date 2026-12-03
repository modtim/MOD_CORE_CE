"""BUILD-INGRESS-STACKCALL-GRANTS-113 — default-deny caller grants for stack calls.

Cross-stack communication is enforced by OWNERSHIP (owner 12-02): a stack
declares who may call it, same tenant only, never across tenant boundaries. A grant row
(``stack_call_grants``) names one caller of a target stack:

  * ``app``          caller_id = an App id (an app key or the app's own stack identity)
  * ``stack``        caller_id = another stack id (that stack's identity token)
  * ``member_keys``  caller_id = 0: any API key, session or workflow run of a
                     member of the SAME tenant (the explicit "keep today's
                     behaviour" grant)

Enforcement point: ``check_call`` runs inside ``stack_call_shared.call_stack``,
so the route AND the Stack Service Call node share it. Platform setting
``stacks.call_grants_enforce`` (``observe`` default / ``enforce``):

  * observe  - no grant -> WARNING ``STACK CALL WOULD BE REFUSED: ...`` and the
               call proceeds (nothing breaks until the owner flips to enforce);
  * enforce  - no grant -> 403 with a plain sentence naming how to grant.

A stack always may call itself. The cross-tenant case never reaches here: the
tenant pin (``get_owned_stack``) answers 404 first.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from sqlalchemy.orm import Session

import models
from product_names import themed_logger

logger = themed_logger(__name__, 'stacks')

KINDS = ("app", "stack", "member_keys")
SETTING_KEY = "stacks.call_grants_enforce"
MODES = ("observe", "enforce")


def validate_mode(value: Any) -> None:
    if str(value).strip().lower() not in MODES:
        raise ValueError("must be 'observe' or 'enforce'")


_last_good_mode: Optional[str] = None


def enforce_mode(db: Session) -> str:
    """``observe`` (default) or ``enforce``.

    * unset/empty value  -> observe (the default);
    * an unrecognised value (e.g. "enforced") fails CLOSED -> enforce + an ERROR;
    * a settings READ error keeps the last successfully read value, else observe,
      with a WARNING (a settings hiccup never breaks a call nor silently flips mode).
    """
    global _last_good_mode
    try:
        from services import platform_settings as _ps
        raw = _ps.get_setting(SETTING_KEY, db=db)
    except Exception as exc:  # noqa: BLE001
        mode = _last_good_mode or "observe"
        logger.warning("STACK CALL GRANTS: could not read %s (%s); using %s",
                       SETTING_KEY, type(exc).__name__, mode)
        return mode
    v = str(raw or "").strip().lower()
    if not v:
        _last_good_mode = "observe"
        return "observe"
    if v in MODES:
        _last_good_mode = v
        return v
    logger.error("STACK CALL GRANTS: %s=%r is not one of %s; failing CLOSED to enforce",
                 SETTING_KEY, v, "/".join(MODES))
    _last_good_mode = "enforce"
    return "enforce"


def resolve_caller(db: Session, request, user: models.User,
                   run_id: Optional[int] = None) -> Tuple[str, int, str]:
    """(kind, id, label) from the VERIFIED credential, never from headers/body.

    * stack identity token -> its targeting App (``app``) else the stack (``stack``)
    * API key bound to an App -> ``app``
    * any other key / interactive session / workflow run -> ``member_keys``
    A workflow run started by a stack (or app key) is that stack/app.
    """
    state = getattr(request, "state", None)
    ident = getattr(state, "auth_stack_identity", None)
    if isinstance(ident, dict):
        if ident.get("app_id") is not None:
            return "app", int(ident["app_id"]), f"app {int(ident['app_id'])}"
        if ident.get("stack_id") is not None:
            return "stack", int(ident["stack_id"]), f"stack {int(ident['stack_id'])}"
    key_id = getattr(state, "auth_api_key_id", None)
    if key_id is None and request is not None and not hasattr(state, "auth_channel"):
        try:
            from utils import request_principal as _rp
            _k = _rp.get_api_key()
            key_id = getattr(_k, "id", None) if _k is not None else None
        except Exception:  # noqa: BLE001
            key_id = None
    if key_id is not None:
        key = db.query(models.ApiKey).filter(models.ApiKey.id == int(key_id)).first()
        if key is not None and getattr(key, "app_id", None):
            return "app", int(key.app_id), f"app {int(key.app_id)}"
    if run_id is not None:
        try:
            # FIX-REVIEW-HOSTPORT-GRANTS-113 (finding 10): the run row is a
            # lookup by id alone, so a caller naming another tenant's run id
            # resolved as THAT tenant's stack/app caller — a cross-tenant grant
            # match. Pin the row to the caller's tenant (same posture as every
            # other tenant-scoped lookup here): a foreign run id is simply not
            # a run this caller has, and falls back to `member_keys` for the
            # caller's own tenant.
            run = db.query(models.WorkflowRun).filter(
                models.WorkflowRun.id == int(run_id),
                models.WorkflowRun.tenant_id == int(user.tenant_id)).first()
        except Exception:  # noqa: BLE001
            run = None
        if run is not None and getattr(run, "initiated_by_stack_id", None):
            sid = int(run.initiated_by_stack_id)
            return "stack", sid, f"stack {sid} (workflow run {int(run_id)})"
        if run is not None and getattr(run, "initiated_by_api_key_id", None):
            k = db.query(models.ApiKey).filter(
                models.ApiKey.id == int(run.initiated_by_api_key_id)).first()
            if k is not None and getattr(k, "app_id", None):
                return "app", int(k.app_id), f"app {int(k.app_id)} (workflow run {int(run_id)})"
        return "member_keys", 0, f"workflow run {int(run_id)} of user {int(user.id)}"
    return "member_keys", 0, f"tenant member user {int(user.id)}"


def _rows(db: Session, stack_id: int, tenant_id: int):
    return (db.query(models.StackCallGrant)
            .filter(models.StackCallGrant.stack_id == int(stack_id),
                    models.StackCallGrant.tenant_id == int(tenant_id)))


def has_grant(db: Session, stack, kind: str, caller_id: int) -> bool:
    q = _rows(db, stack.id, stack.tenant_id)
    if kind == "member_keys":
        return q.filter(models.StackCallGrant.caller_kind == "member_keys").first() is not None
    return q.filter(models.StackCallGrant.caller_kind == kind,
                    models.StackCallGrant.caller_id == int(caller_id)).first() is not None


def _how_to_grant(stack_id: int, kind: str, caller_id: int) -> str:
    who = ("any member key of this tenant" if kind == "member_keys"
           else f"{kind} {int(caller_id)}")
    return (f"Add a grant for {who} with POST /v1/stacks/{int(stack_id)}/call-grants "
            f"(stack owner or admin), or turn the check off by setting "
            f"stacks.call_grants_enforce to observe.")


def check_call(db: Session, user: models.User, stack, request=None,
               run_id: Optional[int] = None, source: Optional[str] = None) -> None:
    """Raise 403 when ``stack`` has no grant matching the caller and the
    platform is in ``enforce`` mode; in ``observe`` mode log and allow."""
    kind, cid, label = resolve_caller(db, request, user, run_id=run_id)
    if kind == "stack" and int(cid) == int(stack.id):
        return  # a stack may always call itself
    if has_grant(db, stack, kind, cid):
        return
    if enforce_mode(db) == "enforce":
        raise HTTPException(
            status_code=403,
            detail=(f"{label} is not allowed to call stack {int(stack.id)}: "
                    f"no call grant. " + _how_to_grant(stack.id, kind, cid)))
    logger.warning("STACK CALL WOULD BE REFUSED: %s -> stack %s: no grant",
                   label, int(stack.id))


# --- grant management (used by routers/persistent_stacks/stack_call_grants.py) ---

def check_endpoint(db: Session, user: models.User, stack, request=None,
                   run_id: Optional[int] = None) -> None:
    """FIX-REVIEW-HOSTPORT-GRANTS-113 (finding 10): `GET /stacks/{id}/endpoint`
    answers with the worker host, the published host-port endpoint and the
    per-service MagicDNS names — the same reachability facts a stack call needs
    — but it ran NO grant check, so every tenant member (and, on the mesh, any
    caller who learned a stack id) got the dial address of a stack that had
    refused them a call. Same default-deny posture as `check_call`: observe
    warns, enforce 403s with the same sentence.

    Ordering matters: the caller runs this AFTER the tenant pin, so a
    cross-tenant stack id is still the pin's 404 and a 403 never confirms that
    someone else's stack exists.
    """
    kind, cid, label = resolve_caller(db, request, user, run_id=run_id)
    if kind == "stack" and int(cid) == int(stack.id):
        return  # a stack always sees itself
    if has_grant(db, stack, kind, cid):
        return
    if enforce_mode(db) == "enforce":
        raise HTTPException(
            status_code=403,
            detail=(f"{label} is not allowed to see stack {int(stack.id)}'s "
                    f"endpoint: no call grant. " + _how_to_grant(stack.id, kind, cid)))
    logger.warning("STACK ENDPOINT VIEW WOULD BE REFUSED: %s -> stack %s: no grant",
                   label, int(stack.id))


def _grant_manager_refusal(db: Session, user: models.User, request=None) -> None:
    """FIX-REVIEW-HOSTPORT-GRANTS-113 (finding 10, second half): managing WHO
    may call a stack is a human decision. The router-wide stack:author gate
    admits a stack-pinned deploy key, and the funnel resolves an App key /
    tenant service account to a User too, so the verdict is asserted HERE:
    only a human principal (not a service account, not a stack-pinned key, not
    an App key) may add or remove grants. A refused principal gets 403 with a
    plain sentence and writes no grant row.
    """
    if getattr(user, "is_service_account", False):
        raise HTTPException(
            status_code=403,
            detail="Grants are managed by a human stack owner or platform admin, "
                   "not a platform/tenant service principal.")
    # A stack identity token (the stack-pinned credential the funnel resolves
    # as a Bearer) is never a human principal either.
    if isinstance(getattr(getattr(request, "state", None),
                           "auth_stack_identity", None), dict):
        raise HTTPException(
            status_code=403,
            detail="A stack identity token cannot manage call grants; use a "
                   "human session or an author-scoped key.")
    key = None
    try:
        from utils.request_principal import get_api_key
        key = get_api_key()
    except Exception:  # noqa: BLE001
        key = None
    if key is None:
        key_id = getattr(getattr(request, "state", None),
                         "auth_api_key_id", None)
        if key_id is not None and db is not None:
            try:
                key = (db.query(models.ApiKey)
                       .filter(models.ApiKey.id == int(key_id)).first())
            except Exception:  # noqa: BLE001 — a failed lookup is not a caller
                key = None
    if key is None:
        return  # a human bearer / session caller
    if getattr(key, "service_account_id", None) is not None:
        raise HTTPException(
            status_code=403,
            detail="A tenant service-account key cannot manage call grants; "
                   "use a human session or an author-scoped key.")
    if getattr(key, "app_id", None) is not None:
        raise HTTPException(
            status_code=403,
            detail="An App key cannot manage call grants; use a human session "
                   "or an author-scoped key.")
    from services import app_key_scope as _aks
    if _aks.is_stack_pinned_key(key):
        raise HTTPException(
            status_code=403,
            detail="A stack-pinned deploy key cannot manage call grants; "
                   "use a human session or an author-scoped key.")


def grant_dict(g) -> Dict[str, Any]:
    return {"id": int(g.id), "stack_id": int(g.stack_id),
            "caller_kind": g.caller_kind, "caller_id": int(g.caller_id or 0),
            "created_by": g.created_by,
            "created_at": g.created_at.isoformat() if g.created_at else None}


def list_grants(db: Session, stack) -> List[Dict[str, Any]]:
    rows = _rows(db, stack.id, stack.tenant_id).order_by(models.StackCallGrant.id).all()
    return [grant_dict(g) for g in rows]


def _audit(db: Session, user: models.User, name: str, details: Dict[str, Any]) -> None:
    try:
        db.add(models.AuditEvent(tenant_id=user.tenant_id, user_id=user.id,
                                 event_name=name, details=details))
        db.commit()
    except Exception:  # noqa: BLE001 - audit must never break the write
        db.rollback()
        logger.exception("stack_call_grants: audit write failed")


def add_grant(db: Session, stack, user: models.User, kind: str,
              caller_id: Optional[int]) -> Dict[str, Any]:
    kind = (kind or "").strip().lower()
    if kind not in KINDS:
        raise HTTPException(status_code=422,
                            detail="caller_kind must be one of: app, stack, member_keys")
    if kind == "member_keys":
        cid = 0
    else:
        if caller_id is None or int(caller_id) <= 0:
            raise HTTPException(status_code=422,
                                detail=f"caller_id is required for caller_kind {kind}")
        cid = int(caller_id)
        # Same tenant only: a caller in another tenant is reported as not found.
        if kind == "app":
            ok = (db.query(models.App).filter(
                models.App.id == cid, models.App.tenant_id == stack.tenant_id,
                models.App.deleted_at.is_(None)).first() is not None)
        else:
            ok = (db.query(models.PersistentStack).filter(
                models.PersistentStack.id == cid,
                models.PersistentStack.tenant_id == stack.tenant_id).first() is not None)
        if not ok:
            raise HTTPException(status_code=404, detail=f"{kind} {cid} not found")
    existing = _rows(db, stack.id, stack.tenant_id).filter(
        models.StackCallGrant.caller_kind == kind,
        models.StackCallGrant.caller_id == cid).first()
    if existing is not None:
        return grant_dict(existing)  # idempotent add
    g = models.StackCallGrant(tenant_id=stack.tenant_id, stack_id=stack.id,
                              caller_kind=kind, caller_id=cid, created_by=user.id)
    db.add(g)
    db.commit()
    db.refresh(g)
    _audit(db, user, "stack_call_grant_added",
           {"stack_id": int(stack.id), "caller_kind": kind, "caller_id": cid})
    return grant_dict(g)


def remove_grant(db: Session, stack, user: models.User, grant_id: int) -> None:
    g = _rows(db, stack.id, stack.tenant_id).filter(
        models.StackCallGrant.id == int(grant_id)).first()
    if g is None:
        raise HTTPException(status_code=404, detail="Grant not found")
    details = {"stack_id": int(stack.id), "caller_kind": g.caller_kind,
               "caller_id": int(g.caller_id or 0)}
    db.delete(g)
    db.commit()
    _audit(db, user, "stack_call_grant_removed", details)
