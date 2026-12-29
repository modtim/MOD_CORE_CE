"""BUILD-INGRESS-STACKCALL-GRANTS-113 — who may call a stack through MOD.

    GET    /v1/stacks/{id}/call-grants
    POST   /v1/stacks/{id}/call-grants     (PUT is the same idempotent add)
    DELETE /v1/stacks/{id}/call-grants/{grant_id}

Stack author/admin only (the router-wide STACK_AUTHOR gate in
routers/persistent_stacks/__init__.py); the tenant is pinned by `_get_owned`
(cross-tenant stack id -> 404) and a grant's caller must live in the SAME
tenant. Enforcement lives in services/stack_call_grants.check_call, and the
same check now guards GET /stacks/{id}/endpoint (the dial address).

FIX-REVIEW-HOSTPORT-GRANTS-113 (finding 10): managing grants is a human
decision, so `_grants._grant_manager_refusal` runs on the writes — the router
gate admits a stack-pinned deploy key and the funnel resolves App keys /
service accounts to a User, none of which may decide who can call a stack.

API-GRAMMAR INC-2 (12-16): POST/PUT are FROZEN — the service refuses every
new grant with 403 (no new raw-tunnel path grants during the migration to
declared operations). GET (list) and DELETE (revoke) keep working, and every
existing grant keeps enforcing exactly as before.
"""
from __future__ import annotations

from typing import Any, List, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from ._shared import Session, models, get_db, get_current_user, _get_owned
from fastapi import Request

router = APIRouter()


class CallGrantIn(BaseModel):
    caller_kind: str  # app | stack | member_keys
    caller_id: Optional[int] = None  # omitted for member_keys
    # Optional path-level limits: [{"service"?, "methods"?, "path"}]. Omitted or
    # null = the whole stack. Validated in services/stack_call_grants (422).
    allowed_rules: Optional[List[Any]] = None


def _rules_arg(body: "CallGrantIn"):
    """allowed_rules only when the client sent the field (PUT can clear it
    with an explicit null); omitted keeps today's behaviour exactly."""
    from services import stack_call_grants as _g
    fields = getattr(body, "model_fields_set", None)
    if fields is None:
        fields = getattr(body, "__fields_set__", set())
    return body.allowed_rules if "allowed_rules" in fields else _g._UNSET


@router.get("/{stack_id}/call-grants")
def list_call_grants(stack_id: int, db: Session = Depends(get_db),
                     user: models.User = Depends(get_current_user)):
    """Callers allowed to call this stack through MOD (same tenant only)."""
    from services import stack_call_grants as _g
    stack = _get_owned(db, stack_id, user)
    return {"stack_id": int(stack.id), "mode": _g.enforce_mode(db),
            "grants": _g.list_grants(db, stack)}


@router.post("/{stack_id}/call-grants", status_code=201)
def add_call_grant(stack_id: int, request: Request, body: CallGrantIn,
                   db: Session = Depends(get_db),
                   user: models.User = Depends(get_current_user)):
    """Allow an app, another stack, or any member key of this tenant."""
    from services import stack_call_grants as _g
    stack = _get_owned(db, stack_id, user)
    _g._grant_manager_refusal(db, user, request=request)
    return _g.add_grant(db, stack, user, body.caller_kind, body.caller_id,
                        allowed_rules=_rules_arg(body))


@router.put("/{stack_id}/call-grants", status_code=200)
def put_call_grant(stack_id: int, request: Request, body: CallGrantIn,
                   db: Session = Depends(get_db),
                   user: models.User = Depends(get_current_user)):
    """Same as POST (idempotent add), for clients that prefer PUT."""
    # Also sets / replaces / clears ("allowed_rules": null) the path limits of an
    # existing grant (kept out of the docstring: it is the OpenAPI description).
    from services import stack_call_grants as _g
    stack = _get_owned(db, stack_id, user)
    _g._grant_manager_refusal(db, user, request=request)
    return _g.add_grant(db, stack, user, body.caller_kind, body.caller_id,
                        allowed_rules=_rules_arg(body), replace=True)


@router.delete("/{stack_id}/call-grants/{grant_id}", status_code=204)
def delete_call_grant(stack_id: int, grant_id: int, request: Request,
                      db: Session = Depends(get_db),
                      user: models.User = Depends(get_current_user)):
    from services import stack_call_grants as _g
    stack = _get_owned(db, stack_id, user)
    _g._grant_manager_refusal(db, user, request=request)
    _g.remove_grant(db, stack, user, grant_id)
    return None
