from __future__ import annotations
from ._shared import *  # noqa: F401,F403
from routers.persistent_stacks import _require_platform_admin, _require_stack_author  # noqa: F401  (defined in __init__; keeps __module__ stable)

from fastapi import APIRouter  # noqa: F811  (local, prefix-free; the aggregator carries prefix/tags/deps)
from dependencies import require_bearer_or_api_key  # noqa: F401,F811
from pydantic import BaseModel, ConfigDict, StrictBool, model_validator  # noqa: F401,F811
from services import stack_git_policy as _gp  # noqa: F401,F811 (GIT-BROKER-POLICY-1128)
from routers.persistent_stacks._shared import _is_tenant_admin  # noqa: F401,F811
from utils.http_errors import ApiError  # noqa: F401,F811
from services import stack_identity as _si  # noqa: F401,F811

router = APIRouter()


def _err(description: str) -> dict:
    """responses= entry shape (persistent_stacks.py:1779) — same ErrorResponse model, own words."""
    return {"model": schemas.ErrorResponse, "description": description}


class StackIdentityRotateOut(BaseModel):
    """The read-back of an on-demand rotation: WHAT happened, never the token.

    `token_expires_at` is the new expiry (metadata), not a secret; the token
    itself only ever travels to the worker over the refresh dispatch."""
    stack_id: int
    status: str
    reason: Optional[str] = None
    token_expires_at: Optional[str] = None

@router.post("/{stack_id}/start", response_model=schemas.PersistentStack)
def start_stack(stack_id: int,
                db: Session = Depends(get_db),
                user: models.User = Depends(get_current_user)):
    """Resume a deliberately stopped stack.

    Sets desired state back to running so reconciliation resumes caring about
    it. If its host still has the containers, this starts them; if the stack is
    running nowhere, the reconciler closes the gap on its next pass — which is
    why this does not itself dispatch a deploy.
    """
    stack = _get_owned(db, stack_id, user)
    if stack.status == "torn_down":
        raise HTTPException(
            status_code=409,
            detail="Stack was torn down — its storage is gone. Deploy it again "
                   "rather than starting it.")

    stack.desired_state = "running"
    if stack.target_worker:
        _dispatch_stack_task(db, stack.target_worker, stack.tenant_id, "start",
                             _project_name(stack), stack_id=stack.id)
        _publish_event("task:available:CPU")
    stack.status_reason = None
    # persistent-stack-billing §2.3/§4.5 — waking re-arms the meter from NOW, so
    # the stopped window (including a spend-ceiling scale-to-zero) is never
    # back-charged. reservation_units is unchanged (the spec did not change).
    stack.metered_through_at = datetime.now(timezone.utc)
    _audit_stack(db, "STACK_STARTED", stack, user, {"host": stack.target_worker})
    db.commit()
    db.refresh(stack)
    return _out(stack)

@router.put("/{stack_id}/ha-class", response_model=schemas.PersistentStack, dependencies=[Depends(_require_platform_admin)])
def set_ha_class(stack_id: int,
                 ha_class: str,
                 db: Session = Depends(get_db),
                 user: models.User = Depends(get_current_user)):
    """Declare whether automatic re-placement is correct for this stack.

    Not a preference — a statement about what the service keeps:

      stateless        nothing to move; re-place freely
      cache_backed     local data whose loss costs time, not correctness. vLLM
                       is this: HuggingFace weights are a cache, so a re-placed
                       stack serves correctly after a cold download
      snapshot_restore data returns from MinIO with an RPO of the last
                       snapshot; re-placement is correct only if that RPO is
                       acceptable for this service
      external         the app replicates its own data; MOD's only job is not
                       running two primaries

    Only `stateless` and `cache_backed` are ever auto-re-placed.
    """
    valid = ("stateless", "cache_backed", "snapshot_restore", "external")
    if ha_class not in valid:
        raise HTTPException(status_code=422,
                            detail=f"ha_class must be one of {valid}")
    stack = _get_owned(db, stack_id, user)
    previous = stack.ha_class
    stack.ha_class = ha_class
    _audit_stack(db, "STACK_HA_CLASS_SET", stack, user,
                 {"from": previous, "to": ha_class})
    db.commit()
    db.refresh(stack)
    return _out(stack)

@router.post(
    "/{stack_id}/identity-rotate",
    response_model=StackIdentityRotateOut,
    responses={
        404: _err("No stack with that id is owned by the caller (code not_found)."),
        409: _err("code stack_deleted: the stack row is soft-deleted; or code "
                  "rotation_in_progress: another rotation holds this stack's lock."),
    },
)
def rotate_stack_identity(stack_id: int,
                         db: Session = Depends(get_db),
                         user: models.User = Depends(require_bearer_or_api_key)):
    """30.6.8 c8-B — ask for an identity rotation NOW instead of waiting for the tick.

    Owner-only (`_get_owned` runs FIRST, so a foreign tenant's stack 404s) and
    under the router-wide STACK_AUTHOR gate. All the hard parts — the per-stack
    advisory lock, the re-mint, the redeploy_required gates and the
    `refresh_secret_files` dispatch — live in `push_rotated_identity`, which is
    called EXACTLY ONCE and never re-implemented here. `redeploy_required` is a
    200, not an error: nothing was rotated in place, so the UI tells the user to
    redeploy. Only a lock collision (another rotation already running on this
    stack) is a 409. No token, and nothing token-shaped, is echoed or audited.
    """
    stack = _get_owned(db, stack_id, user)
    if stack.status == "deleted":
        raise ApiError(409, "stack_deleted", "Persistent stack is deleted")

    result = _si.push_rotated_identity(db, stack)
    status, reason = result["status"], result.get("reason")

    if status == "skipped" and reason in ("in_progress", "lock_unreadable"):
        raise ApiError(409, "rotation_in_progress",
                       "Another identity rotation already holds this stack's lock")

    _audit_stack(db, "STACK_IDENTITY_ROTATE_REQUESTED", stack, user,
                 {"result": status, "reason": reason})
    db.commit()
    return {"stack_id": stack.id, "status": status, "reason": reason,
            "token_expires_at": result.get("token_expires_at")}


# =============================================================================
# stack-call caller-identity design slice 2b — the per-stack caller-identity
# config endpoint pair (GET/PUT /v1/stacks/{stack_id}/caller-identity).
#
# The tenant-admin setter for the NEW persistent_stacks.caller_identity_config
# JSONB column (slice 2a migration). Shape copied from `set_ha_class` above:
# same verb, same `_get_owned` tenant scoping (a foreign tenant's stack 404s —
# threat case 1), same `_audit_stack` call, same commit point.
#
# Q-2 (owner decision, owner 11-27 = option A): on_behalf_of is OPT-IN per stack
# AND requires a MANDATORY non-empty allowed_workflow_ids list — enabled=true
# with a null/empty list is refused 422, so delegation can never be enabled
# without an explicit allowlist. (The design's 2b-3 "null = no extra
# restriction" reading is NOT implemented; if Tim ever answers otherwise,
# only the one validation branch below changes.)
#
# NO platform-switch gate here: an admin may pre-configure while
# `stacks.call_identity_claim_enabled` is off; the EFFECT needs BOTH the switch
# and this config, and that AND is wired in slice 4, not here. CE: no quantity
# cap on the list length, no paid gate — the route is tenant-admin only.
# =============================================================================


class CallerIdentityOnBehalfOf(BaseModel):
    """The delegation half of the config. `enabled` is a STRICT bool:
    `"yes"`/`1`/`"true"` are rejected 422, never coerced (threat case 4).
    `extra="forbid"` so a typo'd or smuggled key 422s instead of being
    ignored. `enabled_by_user_id`/`enabled_at` are server-set bookkeeping
    (who first turned it on, when) — a client-sent value is never trusted."""
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool = False
    allowed_workflow_ids: Optional[list[int]] = None
    # OBO-ALLOWED-PARAMETER-NAMES (V:1.1.3): {"<workflow_id>": ["NAME", ...]}
    # — the run-start parameter names an OBO call may set per allowed
    # workflow. Absent/missing entry = NO parameters allowed (fail closed).
    allowed_parameter_names: Optional[dict[str, list[str]]] = None
    enabled_by_user_id: Optional[int] = None
    enabled_at: Optional[str] = None


class CallerIdentityConfig(BaseModel):
    """PUT body: the whole per-stack caller-identity config.
    Defaults false/false/null so nothing changes for any existing stack."""
    model_config = ConfigDict(extra="forbid")
    identity_claim: StrictBool = False
    on_behalf_of: CallerIdentityOnBehalfOf = \
        CallerIdentityOnBehalfOf()


class CallerIdentityConfigOut(BaseModel):
    """The read-back: the config we just stored (or the stored one on GET),
    plus the stack's id. Booleans, ids and timestamps only — NEVER a token or
    secret-shaped value, so the audit `extra` and this response stay clean."""
    stack_id: int
    identity_claim: bool
    on_behalf_of: CallerIdentityOnBehalfOf


def _require_tenant_admin(
        current_user: models.User = Depends(require_bearer_or_api_key)) -> models.User:
    """Tenant admin = a platform admin, or the tenant's own top-level account
    (no parent) — `_is_tenant_admin` from _shared, the SAME predicate the
    assistant admin surface uses. A child (sub-user) of the tenant is refused
    403 "Tenant admin only"; the funnel above already 401s an anonymous call
    and `_get_owned` 404s a foreign tenant's stack, so this dependency only
    adds the tier check."""
    if not _is_tenant_admin(current_user):
        raise HTTPException(status_code=403, detail="Tenant admin only")
    return current_user


@router.get("/{stack_id}/caller-identity",
            response_model=CallerIdentityConfigOut,
            dependencies=[Depends(_require_tenant_admin)])
def get_caller_identity(stack_id: int,
                        db: Session = Depends(get_db),
                        user: models.User = Depends(require_bearer_or_api_key)):
    """Read a stack's caller-identity config (tenant-admin only).

    A stack nobody configured yet (column NULL) reads back the DEFAULT body —
    identity_claim false, on_behalf_of disabled, allowlist null — so an
    upgraded install changes nothing for existing stacks. Cross-tenant stack
    ids 404 (`_get_owned` runs first, so a foreign tenant's row is invisible —
    no existence leak).
    """
    stack = _get_owned(db, stack_id, user)
    cfg = stack.caller_identity_config
    if not isinstance(cfg, dict):
        cfg = {"identity_claim": False,
               "on_behalf_of": {"enabled": False, "allowed_workflow_ids": None}}
    return {"stack_id": stack.id,
            "identity_claim": bool(cfg.get("identity_claim")),
            "on_behalf_of": cfg.get("on_behalf_of") or {}}


@router.put("/{stack_id}/caller-identity",
            response_model=CallerIdentityConfigOut,
            dependencies=[Depends(_require_tenant_admin)])
def set_caller_identity(stack_id: int,
                        body: CallerIdentityConfig,
                        db: Session = Depends(get_db),
                        user: models.User = Depends(require_bearer_or_api_key)):
    """Set a stack's caller-identity config (tenant-admin only).

    Q-2 (option A, owner 11-27): `on_behalf_of.enabled=true` REQUIRES a
    non-empty `allowed_workflow_ids` — enabled with a null or empty list is
    a 422, so delegation is never on without an explicit allowlist. Every
    id sent must be a workflow of the caller's tenant: an id of another
    tenant (or a nonexistent one) 422s listing ONLY the ids the caller sent
    (no existence oracle for foreign ids). `enabled=false` stores the list
    as sent but the runtime ignores it. On a false->true enable the server
    stamps `enabled_by_user_id`/`enabled_at`; on disable the last values
    survive. A NEW dict is written to the JSONB column (never an in-place
    mutation, so no flag_modified hazard), and the change is audited as
    `stack_caller_identity_changed` with old and new — booleans, ids and
    timestamps only, never a token.
    """
    stack = _get_owned(db, stack_id, user)

    obo = body.on_behalf_of
    if obo.enabled and not obo.allowed_workflow_ids:
        raise HTTPException(
            status_code=422,
            detail="allowed_workflow_ids must be a non-empty list when on_behalf_of is enabled")

    ids = None
    if obo.allowed_workflow_ids:
        ids = list(dict.fromkeys(obo.allowed_workflow_ids))  # dedupe, keep order
        owned = {row[0] for row in db.query(
            models.Workflow.id).filter(
            models.Workflow.tenant_id == user.tenant_id,
            models.Workflow.id.in_(ids)).all()}
        missing = [i for i in ids if i not in owned]
        if missing:
            raise HTTPException(
                status_code=422,
                detail=f"allowed_workflow_ids reference unknown or foreign-tenant workflow ids: {missing}")

    names_map = None
    if obo.allowed_parameter_names:
        names_map = {}
        for k, v in obo.allowed_parameter_names.items():
            if not str(k).isdigit() or int(k) not in (ids or []):
                raise HTTPException(
                    status_code=422,
                    detail="allowed_parameter_names keys must be workflow ids in allowed_workflow_ids")
            clean = list(dict.fromkeys(v))
            if any((not n) or len(n) > 128 or n != n.strip() for n in clean):
                raise HTTPException(
                    status_code=422,
                    detail="allowed_parameter_names entries must be non-empty names (max 128 chars)")
            names_map[str(int(k))] = clean

    old_cfg = stack.caller_identity_config if isinstance(
        stack.caller_identity_config, dict) else None
    old_obo = (old_cfg or {}).get("on_behalf_of") or {}
    new_obo = {"enabled": bool(obo.enabled), "allowed_workflow_ids": ids}
    if names_map is not None:
        new_obo["allowed_parameter_names"] = names_map
    if obo.enabled and not old_obo.get("enabled"):
        new_obo["enabled_by_user_id"] = user.id
        new_obo["enabled_at"] = datetime.now(timezone.utc).isoformat()
    else:
        new_obo["enabled_by_user_id"] = old_obo.get("enabled_by_user_id")
        new_obo["enabled_at"] = old_obo.get("enabled_at")
    # GIT-BROKER-POLICY-1128 TRAP: the column is SHARED — a caller-identity
    # PUT must not wipe a stored `git_broker` policy (read-modify-write into a
    # NEW dict: identity_claim/on_behalf_of are set below, everything else —
    # today only git_broker — carries over).
    new_cfg = dict(old_cfg or {})
    new_cfg["identity_claim"] = bool(body.identity_claim)
    new_cfg["on_behalf_of"] = new_obo

    stack.caller_identity_config = new_cfg
    _audit_stack(db, "stack_caller_identity_changed", stack, user,
                 {"old": old_cfg, "new": new_cfg})
    db.commit()
    db.refresh(stack)
    return {"stack_id": stack.id,
            "identity_claim": new_cfg["identity_claim"],
            "on_behalf_of": new_obo}


# =============================================================================
# GIT-BROKER-POLICY-1128 — the per-stack git broker policy pair
# (GET/PUT /v1/stacks/{stack_id}/git-policy).
#
# Same tenant-admin setter shape as the caller-identity pair above: same
# `_require_tenant_admin`, same `_get_owned` tenant scoping (a foreign
# tenant's stack 404s — no existence oracle), same `_audit_stack` + own
# db.commit(). The policy lives under the `git_broker` key of the SAME
# caller_identity_config JSONB (no migration). DEFAULT DENY: a stack nobody
# configured reads back all-disabled and the broker refuses everything.
#
# TRAP (fixed here, both directions): caller-identity PUT and git-policy PUT
# share ONE column, so each REPLACES the whole dict and MUST carry the other
# key over (read-modify-write into a NEW dict — never in-place, no flag_modified,
# no JSONB operators). A stack identity token is refused on the PUT by the
# default-deny shared funnel (the path is in no allowlist): the stack can never
# edit its own policy.
# =============================================================================


class GitPolicyIn(BaseModel):
    """PUT body: enabled + repos only. `updated_by_user_id`/`updated_at` are
    NOT accepted (extra="forbid" 422s a client-sent value): the server stamps
    them from the authenticated caller and now()."""
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool = False
    repos: list[_gp.GitRepoPolicy] = []

    @model_validator(mode="after")
    def _invariants(self):
        _gp._policy_invariants(self)
        return self


class GitPolicyOut(BaseModel):
    """The read-back: the stack's id plus the STORED policy (defaults on a
    never-configured stack). Booleans, ids, patterns and timestamps only —
    never a token, never a secret-shaped value (the vault credential lives
    only in the tenant vault; this model could not carry one anyway)."""
    stack_id: int
    policy: _gp.GitPolicy


@router.get("/{stack_id}/git-policy",
            response_model=GitPolicyOut,
            dependencies=[Depends(_require_tenant_admin)])
def get_git_policy(stack_id: int,
                   db: Session = Depends(get_db),
                   user: models.User = Depends(require_bearer_or_api_key)):
    """Read a stack's git broker policy (tenant-admin only).

    DEFAULT DENY: a NULL column, a missing `git_broker` key or a stored value
    that fails validation all read back the all-disabled policy (`policy_for_stack`
    logs a warning without the value). Cross-tenant ids 404 (`_get_owned` first).
    """
    stack = _get_owned(db, stack_id, user)
    return {"stack_id": stack.id, "policy": _gp.policy_for_stack(stack)}


@router.put("/{stack_id}/git-policy",
            response_model=GitPolicyOut,
            dependencies=[Depends(_require_tenant_admin)])
def set_git_policy(stack_id: int,
                   body: GitPolicyIn,
                   db: Session = Depends(get_db),
                   user: models.User = Depends(require_bearer_or_api_key)):
    """Set a stack's git broker policy (tenant-admin only; the stack itself
    can never call this — its identity token is refused by the default-deny
    route scope).

    The policy is ONE key (`git_broker`) inside the caller_identity_config
    JSONB, so the write is a read-modify-write into a NEW dict that CARRIES
    OVER the existing identity_claim/on_behalf_of (the reverse direction —
    caller-identity PUT carrying git_broker — lives in set_caller_identity).
    `updated_by_user_id`/`updated_at` are server-set. Audited as
    `stack_git_policy_set` with old and new (booleans, patterns, ids only).
    """
    stack = _get_owned(db, stack_id, user)
    old_cfg = stack.caller_identity_config if isinstance(
        stack.caller_identity_config, dict) else None
    old_policy = (old_cfg or {}).get(_gp.GIT_POLICY_KEY)

    # 12-21.REPO-ACCESS-GRANTS (design §1.3): a repo_id link must point at a
    # LIVE git repo of THIS tenant — refuse the write otherwise (422).
    try:
        _gp.validate_repo_links(db, stack, body.repos)
    except ValueError as exc:
        raise HTTPException(status_code=422,
                            detail={"code": "invalid_repo_link",
                                    "detail": str(exc)}) from None

    new_policy = body.model_dump(mode="json")
    new_policy["updated_by_user_id"] = user.id
    new_policy["updated_at"] = datetime.now(timezone.utc).isoformat()

    new_cfg = dict(old_cfg or {})  # carry identity_claim/on_behalf_of over
    new_cfg[_gp.GIT_POLICY_KEY] = new_policy
    stack.caller_identity_config = new_cfg
    _audit_stack(db, "stack_git_policy_set", stack, user,
                 {"old": old_policy, "new": new_policy})
    db.commit()
    db.refresh(stack)
    return {"stack_id": stack.id, "policy": new_policy}


__all__ = [
    'start_stack',
    'set_ha_class',
    'rotate_stack_identity',
    'get_caller_identity',
    'set_caller_identity',
    'get_git_policy',
    'set_git_policy',
]
