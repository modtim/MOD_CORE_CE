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

API-GRAMMAR INC-2 (12-16): the raw tunnel is FROZEN while MOD migrates to
declared operations. ``add_grant`` refuses every NEW grant (any caller kind,
with or without path rules) with 403; existing grant rows keep working
exactly as before (enforcement, listing, revocation via ``remove_grant``).
One grep point: ``GRANTS_FROZEN`` below. When the migration completes the
whole surface goes away with it.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

from fastapi import HTTPException
from sqlalchemy.orm import Session

import models
from product_names import themed_logger

logger = themed_logger(__name__, 'stacks')

KINDS = ("app", "stack", "member_keys")
SETTING_KEY = "stacks.call_grants_enforce"
MODES = ("observe", "enforce")

# API-GRAMMAR INC-2: the raw stack-call tunnel is frozen during the migration to
# declared operations. No NEW grant rows may be created (the platform write path
# ``add_grant`` refuses); every EXISTING grant keeps working unchanged. This is a
# code policy, not a setting: there is deliberately no toggle to flip back.
GRANTS_FROZEN = True
_FROZEN_DETAIL = ("Stack-call grants are frozen while MOD migrates to declared "
                  "operations: no new grants are accepted. Existing grants keep "
                  "working, and revoking one still works.")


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


# --- optional path-level limits (12-06.STACKCALL-PATH-GRANTS) -------------------
# A grant may carry ``allowed_rules``: [{"service"?: str, "methods"?: [verb],
# "path": pattern}]. No rules (NULL / []) = the whole target stack, exactly as
# before. Patterns are matched on the NORMALIZED call path
# (stack_call_shared._normalize_path): an exact path, ``{param}`` segments that
# match exactly one segment, or a trailing ``/*`` that matches everything under
# a prefix. Matching is case-sensitive on the path (upstream paths are), methods
# are compared upper-cased, and a path that still hides an empty / '.' / '..' /
# encoded-slash segment never matches any rule.

HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
MAX_RULES = 50
MAX_RULE_FIELD_CHARS = 200
_RULE_KEYS = {"service", "methods", "path"}
_PARAM_SEG = re.compile(r"^\{[A-Za-z_][A-Za-z0-9_]*\}$")
_SERVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _bad(msg: str) -> HTTPException:
    return HTTPException(status_code=422, detail=f"allowed_rules: {msg}")


def validate_rules(rules: Any) -> Optional[List[Dict[str, Any]]]:
    """Return the cleaned rule list (None for null/empty) or raise 422."""
    if rules is None:
        return None
    if not isinstance(rules, list):
        raise _bad("must be a list of rules")
    if not rules:
        return None
    if len(rules) > MAX_RULES:
        raise _bad(f"at most {MAX_RULES} rules per grant")
    out: List[Dict[str, Any]] = []
    for i, r in enumerate(rules):
        where = f"rule {i + 1}"
        if not isinstance(r, dict):
            raise _bad(f"{where} must be an object with a path (and optional service, methods)")
        extra = set(r) - _RULE_KEYS
        if extra:
            raise _bad(f"{where} has unknown field(s): {', '.join(sorted(map(str, extra)))}")
        path = r.get("path")
        if not isinstance(path, str) or not path.strip():
            raise _bad(f"{where} needs a non-empty path")
        path = path.strip()
        if len(path) > MAX_RULE_FIELD_CHARS:
            raise _bad(f"{where} path is longer than {MAX_RULE_FIELD_CHARS} characters")
        if not path.startswith("/"):
            raise _bad(f"{where} path must start with '/'")
        segs = path.split("/")[1:]
        for j, seg in enumerate(segs):
            last = j == len(segs) - 1
            if seg in ("..", "."):
                raise _bad(f"{where} path must not contain a '{seg}' segment")
            if seg == "" and not (last and j > 0):
                if path != "/":
                    raise _bad(f"{where} path must not contain empty segments")
            if "*" in seg and not (seg == "*" and last):
                raise _bad(f"{where} path may only use '*' as a trailing '/*'")
            if ("{" in seg or "}" in seg) and not _PARAM_SEG.match(seg):
                raise _bad(f"{where} path parameters must be a whole segment like {{repo}}")
            if "%" in seg or "\\" in seg or "\x00" in seg or "@" in seg:
                raise _bad(f"{where} path contains a character that is not allowed")
        clean: Dict[str, Any] = {"path": path}
        svc = r.get("service")
        if svc is not None:
            if (not isinstance(svc, str) or not _SERVICE_RE.match(svc)
                    or len(svc) > MAX_RULE_FIELD_CHARS):
                raise _bad(f"{where} service must be a compose service name")
            clean["service"] = svc
        methods = r.get("methods")
        if methods is not None:
            if not isinstance(methods, list):
                raise _bad(f"{where} methods must be a list of HTTP verbs")
            ms: List[str] = []
            for m in methods:
                mu = m.strip().upper() if isinstance(m, str) else ""
                if mu not in HTTP_METHODS:
                    raise _bad(f"{where} method {m!r} is not one of {', '.join(HTTP_METHODS)}")
                if mu not in ms:
                    ms.append(mu)
            if ms:  # an empty list means any method, same as omitted
                clean["methods"] = ms
        out.append(clean)
    return out


def _path_segments(path: str) -> Optional[List[str]]:
    """Segments of a normalized call path, or None when the path hides an
    empty / '.' / '..' / encoded-slash segment (never matches a rule)."""
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    body = path[1:]
    if body.endswith("/"):
        body = body[:-1]  # '/v1/repos/' is the same resource as '/v1/repos'
    if body == "":
        return []
    segs = body.split("/")
    for seg in segs:
        dec = unquote(unquote(seg))
        if dec in ("", ".", "..") or "/" in dec or "\\" in dec or "\x00" in dec:
            return None
    return segs


def path_matches(pattern: str, path: str) -> bool:
    psegs = _path_segments(path)
    if psegs is None or not isinstance(pattern, str) or not pattern.startswith("/"):
        return False
    pat = pattern[1:]
    if pat.endswith("/") and pat != "":
        pat = pat[:-1]
    tsegs = pat.split("/") if pat else []
    prefix = bool(tsegs) and tsegs[-1] == "*"
    if prefix:
        tsegs = tsegs[:-1]
        if len(psegs) < len(tsegs) + (1 if tsegs else 0):
            return False
        psegs = psegs[:len(tsegs)]
    elif len(psegs) != len(tsegs):
        return False
    for t, p in zip(tsegs, psegs):
        if _PARAM_SEG.match(t):
            continue
        if t != p:
            return False
    return True


def rule_allows(rule: Dict[str, Any], service: Optional[str],
                method: Optional[str], path: str) -> bool:
    if not isinstance(rule, dict):
        return False
    rs = rule.get("service")
    if rs and rs != service:
        return False
    ms = rule.get("methods")
    if ms and (method or "").upper() not in [str(m).upper() for m in ms]:
        return False
    return path_matches(rule.get("path") or "", path)


def grants_allow(rows: List[Any], service: Optional[str], method: Optional[str],
                 path: Optional[str]) -> bool:
    """True when ANY grant row allows the call; a rule-less row allows all."""
    for g in rows:
        rules = getattr(g, "allowed_rules", None)
        if not rules:
            return True
        if path is None:
            continue
        if any(rule_allows(r, service, method, path) for r in rules):
            return True
    return False


def _caller_rows(db: Session, stack, kind: str, caller_id: int) -> List[Any]:
    q = _rows(db, stack.id, stack.tenant_id)
    if kind == "member_keys":
        return q.filter(models.StackCallGrant.caller_kind == "member_keys").all()
    return q.filter(models.StackCallGrant.caller_kind == kind,
                    models.StackCallGrant.caller_id == int(caller_id)).all()


def has_grant(db: Session, stack, kind: str, caller_id: int) -> bool:
    q = _rows(db, stack.id, stack.tenant_id)
    if kind == "member_keys":
        return q.filter(models.StackCallGrant.caller_kind == "member_keys").first() is not None
    return q.filter(models.StackCallGrant.caller_kind == kind,
                    models.StackCallGrant.caller_id == int(caller_id)).first() is not None


def _how_to_grant(stack_id: int, kind: str, caller_id: int) -> str:
    who = ("any member key of this tenant" if kind == "member_keys"
           else f"{kind} {int(caller_id)}")
    url = f"/v1/stacks/{int(stack_id)}/call-grants"
    if GRANTS_FROZEN:
        # API-GRAMMAR INC-2: never advise a write to the frozen surface.
        return (f"Grants are FROZEN while MOD migrates to declared operations: "
                f"no new grant for {who} can be added ({url} is closed to "
                f"writes). Existing grants keep working; to let calls through "
                f"for now, set stacks.call_grants_enforce to observe.")
    return (f"Add a grant for {who} with POST {url} "
            f"(stack owner or admin), or turn the check off by setting "
            f"stacks.call_grants_enforce to observe.")


def _app_targets_stack(db: Session, app_id: int, stack) -> bool:
    """True when ``app_id`` is a same-tenant App whose target is exactly ``stack``."""
    try:
        app = db.query(models.App).filter(models.App.id == int(app_id)).first()
    except Exception:  # noqa: BLE001 - never widen access on a lookup error
        return False
    return bool(app is not None
                and getattr(app, "target_kind", None) == "stack-service"
                and getattr(app, "stack_id", None) is not None
                and int(app.stack_id) == int(stack.id)
                and int(getattr(app, "tenant_id", -1)) == int(stack.tenant_id))


def check_call(db: Session, user: models.User, stack, request=None,
               run_id: Optional[int] = None, source: Optional[str] = None,
               service: Optional[str] = None, method: Optional[str] = None,
               path: Optional[str] = None) -> None:
    """Raise 403 when ``stack`` has no grant matching the caller and the
    platform is in ``enforce`` mode; in ``observe`` mode log and allow.

    ``service`` / ``method`` / ``path`` (the NORMALIZED call path) are used only
    by grants that carry ``allowed_rules``; a rule-less grant allows the whole
    stack as before. With several grants for the caller, ANY one allowing wins.
    """
    kind, cid, label = resolve_caller(db, request, user, run_id=run_id)
    if kind == "stack" and int(cid) == int(stack.id):
        return  # a stack may always call itself
    if kind == "app" and _app_targets_stack(db, int(cid), stack):
        # An App's own target stack IS "itself": a stack that has an App resolves
        # as that App (see resolve_caller), so without this its own calls, and an
        # App key calling its own stack, would be refused in enforce mode.
        return
    rows = _caller_rows(db, stack, kind, cid)
    if rows and grants_allow(rows, service, method, path):
        return
    mode = enforce_mode(db)
    if rows:  # a grant exists but its path limits do not cover this call
        what = f"{(method or 'GET').upper()} {path or '/'}" + (
            f" on service {service}" if service else "")
        if mode == "enforce":
            raise HTTPException(
                status_code=403,
                detail=(f"{label} is not allowed to call {what} on stack "
                        f"{int(stack.id)}: its grant is limited to specific paths "
                        f"and this one is not listed. " + (
                            "Grants are FROZEN while MOD migrates to declared "
                            "operations: no path can be added to a grant's "
                            f"allowed_rules (/v1/stacks/{int(stack.id)}/"
                            "call-grants is closed to writes). To let calls "
                            "through for now, set stacks.call_grants_enforce "
                            "to observe."
                            if GRANTS_FROZEN else
                            f"Widen the grant by adding this path to "
                            f"allowed_rules with PUT "
                            f"/v1/stacks/{int(stack.id)}/call-grants (stack "
                            f"owner or admin), or turn the check off by setting "
                            f"stacks.call_grants_enforce to observe.")))
        logger.warning("STACK CALL WOULD BE REFUSED: %s -> stack %s: %s not in the "
                       "grant's allowed paths", label, int(stack.id), what)
        return
    if mode == "enforce":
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
    # A path-limited grant does not reveal the stack's dial address: only a
    # whole-stack (rule-less) grant does.
    if any(not g.allowed_rules for g in _caller_rows(db, stack, kind, cid)):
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
            "allowed_rules": (getattr(g, "allowed_rules", None) or None),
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


_UNSET: Any = object()


def add_grant(db: Session, stack, user: models.User, kind: str,
              caller_id: Optional[int], allowed_rules: Any = _UNSET,
              replace: bool = False) -> Dict[str, Any]:
    """Add (idempotent) a grant. ``allowed_rules`` (optional path limits, see
    ``validate_rules``): omitted = whole stack / leave an existing grant alone.
    On an EXISTING grant, ``replace=True`` (PUT) sets/replaces/clears its rules;
    without it (POST) differing rules are refused with 409 so a plain add never
    silently narrows or widens a grant.

    API-GRAMMAR INC-2: FROZEN — every call is refused with 403 while the raw
    tunnel is frozen; no new grant row is ever written from here.
    """
    if GRANTS_FROZEN:
        logger.warning("STACK CALL GRANT REFUSED (grants frozen): stack %s "
                       "caller %s/%s", getattr(stack, "id", "?"), kind, caller_id)
        raise HTTPException(status_code=403, detail=_FROZEN_DETAIL)
    rules_given = allowed_rules is not _UNSET
    rules = validate_rules(allowed_rules) if rules_given else None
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
        if not rules_given or (existing.allowed_rules or None) == rules:
            return grant_dict(existing)  # idempotent add
        if not replace:
            raise HTTPException(
                status_code=409,
                detail=(f"A grant for this caller already exists with different "
                        f"path limits. Change them with PUT "
                        f"/v1/stacks/{int(stack.id)}/call-grants."))
        existing.allowed_rules = rules
        db.commit()
        db.refresh(existing)
        _audit(db, user, "stack_call_grant_updated",
               {"stack_id": int(stack.id), "caller_kind": kind, "caller_id": cid,
                "allowed_rules": rules})
        return grant_dict(existing)
    g = models.StackCallGrant(tenant_id=stack.tenant_id, stack_id=stack.id,
                              caller_kind=kind, caller_id=cid, created_by=user.id,
                              allowed_rules=rules)
    db.add(g)
    db.commit()
    db.refresh(g)
    _audit(db, user, "stack_call_grant_added",
           {"stack_id": int(stack.id), "caller_kind": kind, "caller_id": cid,
            "allowed_rules": rules})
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
