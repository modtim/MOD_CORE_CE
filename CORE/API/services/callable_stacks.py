"""BUILD-CALLABLE-STACKS-ENDPOINT-113 [V:1.1.3] - "which stacks may I call?".

A plain member (no ``stack:author`` capability) cannot list ``/v1/stacks``, so
before this a client had no way to discover what it may call through MOD. This
service answers for the CALLER'S OWN account only, using the stack-call grants
model (``services/stack_call_grants.py``):

* ``observe`` mode  - every same-account stack that exposes an HTTP-callable
  service, each marked ``granted`` true/false (what ``enforce`` would do);
* ``enforce`` mode  - only the stacks with a matching grant (``member_keys``
  for a member key / session / run; the app or stack id for an app key or a
  stack identity). A stack always counts as granted for itself.

The caller kind comes from the VERIFIED credential (``resolve_caller``), never
from headers or the body. The reply is built field by field: stack id, name,
status and the HTTP-callable service names, nothing else (no addresses, ports,
worker names, compose spec, env, secrets or mesh names).
"""
from __future__ import annotations

from typing import Any, Dict, List, Set, Tuple

from sqlalchemy.orm import Session

import models
from services import stack_call_grants as grants
from services.stack_call_shared import _declared_port

# A stack that was torn down can no longer be called, so it is not listed.
_NOT_CALLABLE_STATUSES = ("torn_down",)


def callable_services(stack: models.PersistentStack) -> List[str]:
    """Names of the services a stack-call can reach: those that declare a port
    (the same declaration the call route resolves). Names only."""
    svcs = (stack.compose_spec or {}).get("services") or {}
    if not isinstance(svcs, dict):
        return []
    return sorted(str(n) for n in svcs if _declared_port(stack, n) is not None)


def _grant_keys(db: Session, tenant_id: int) -> Set[Tuple[int, str, int]]:
    rows = (db.query(models.StackCallGrant)
            .filter(models.StackCallGrant.tenant_id == int(tenant_id)).all())
    return {(int(r.stack_id), str(r.caller_kind),
             0 if r.caller_kind == "member_keys" else int(r.caller_id or 0))
            for r in rows}


def list_callable(db: Session, user: models.User, request=None,
                  run_id=None) -> Dict[str, Any]:
    kind, cid, _label = grants.resolve_caller(db, request, user, run_id=run_id)
    mode = grants.enforce_mode(db)
    tenant_id = int(user.tenant_id)
    keys = _grant_keys(db, tenant_id)
    want = (0 if kind == "member_keys" else int(cid))
    stacks = (db.query(models.PersistentStack)
              .filter(models.PersistentStack.tenant_id == tenant_id)
              .order_by(models.PersistentStack.id).all())
    out: List[Dict[str, Any]] = []
    for s in stacks:
        if getattr(s, "status", None) in _NOT_CALLABLE_STATUSES:
            continue
        services = callable_services(s)
        if not services:
            continue
        granted = ((kind == "stack" and int(cid) == int(s.id))
                   or (int(s.id), kind, want) in keys)
        if mode == "enforce" and not granted:
            continue
        out.append({"id": int(s.id), "name": s.name, "status": s.status,
                    "services": services, "granted": bool(granted)})
    return {"mode": mode, "stacks": out}
