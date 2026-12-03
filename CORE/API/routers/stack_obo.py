"""STACK-CALL-CALLER-IDENTITY slice 4 — the "act for the user" run-start endpoint.

    POST /v1/stacks/{stack_id}/on-behalf-of/runs

A stack that opted in (``persistent_stacks.caller_identity_config.on_behalf_of``,
slice 2b; Q-2 = A: opt-in AND a mandatory NON-EMPTY ``allowed_workflow_ids``)
asks MOD to start a workflow run AS one of its callers. Two credentials, both
required, checked by a DEDICATED dependency — the OBO token type is never
wired into ``require_bearer_or_api_key`` or any other auth funnel:

  (a) ``Authorization: Bearer <mod-stack-identity-v1>``: proves WHICH stack is
      calling (``stack_id`` claim pinned to the path id, stack live);
  (b) ``X-MOD-On-Behalf-Of: <mod-stack-obo-v1>``: proves WHICH user the stack
      may act for — minted by MOD for one call in the last 120 s (slice 3).

Design rules 2b-1..2b-9: the run is started by calling ``trigger_workflow_run``
with the acting user as ``current_user`` (every existing gate — folder
``can_process``, tenant-scoped version lookup, credits, dispatch pause — runs
unchanged, nothing copied); the stack's tenant comes from the DB row, never
the token; the allowlist is re-read from the DB every call; the jti is burned
in ``stack_obo_token_uses`` with a request hash (replay -> same run,
different body -> 409); audit on EVERY outcome in a ``finally``, FAIL CLOSED
on audit write failure (Q-4 = refuse); tokens are never logged — stack id and
jti only. Rate limits use a small in-process token bucket keyed on
(stack, user) per minute: ``check_api_rate_limits`` keys on tenant/api-key/
plan only (design U-4), so it cannot key on the pair.

FIX-OBO-MINT-REVIEW-1129 (F-9, INTENTIONALLY NOT ENFORCED): the mint stamps a
``call_ref`` (SHA-256 of method+path+body of the stack CALL that minted it) and
audits it, but this route does NOT compare it against the run request. One
delegation is valid for ANY allowed OBO run of that stack inside the 120 s TTL,
not only the call it was minted for. That matches the design (section 2b never
promised a call binding), so the field is INFORMATIONAL — a trail marker for
auditors, not a binding. Binding at use time would be a behaviour change and
is a separate owner decision; do not read ``call_ref`` as a gate here.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session
# BUILD-REPORTBACK-PERSON-1129 — the bounded second-hop claim (one atomic
# UPDATE ... WHERE, the git broker's shape) + the grant's expiry arithmetic.
from sqlalchemy import update as sa_update
from datetime import datetime, timedelta, timezone

import models
import schemas
from dependencies import get_db
from dependencies import (_enforce_external_gate_for_key_owner, _check_api_key_expiry,
                          require_bearer_or_api_key)
# FIX-OBO-REFRESH-REVIEW-1129 (I-4): the refresh's atomic one-per-old-jti
# claim catches the UNIQUE collision the DB raises on a lost race.
from sqlalchemy.exc import IntegrityError
from crud.workflow_cud import get_workflow_by_id, get_workflow_version_by_id
from routers.workflows import trigger_workflow_run
from services import platform_settings as _platform_settings
from utils.build_task_token import (verify_stack_identity_token,
                                    verify_stack_obo_token,
                                    verify_stack_obo_token_for_refresh,
                                    mint_stack_obo_refresh_token,
                                    OBO_TOKEN_TYPE,
                                    STACK_OBO_TOKEN_MAX_TTL_SECONDS,
                                    STACK_OBO_REFRESH_MAX_GRACE_SECONDS)

router = APIRouter(prefix="/stacks", tags=["Stack OBO"])

GENERIC_401 = "Invalid credentials"
# BUILD-REPORTBACK-PERSON-1129 — the report-back grant window's default
# (owner D-2 = 86400 s). The CODE default; the admin-tunable registry row is
# ``stacks.report_back.grant_ttl_seconds``. A settings-read failure falls back
# to THIS, never to unlimited.
REPORT_BACK_GRANT_DEFAULT_TTL_SECONDS = 86400


class StackOboRunRequest(BaseModel):
    """POST body. ``idempotency_key`` is REQUIRED here (the plain run route
    has it optional; a stack retrying after a dropped response must not
    start a second run). ``parameters`` carries the same shape as
    ``schemas.WorkflowRunRequest.extra_variables``."""
    model_config = ConfigDict(extra="forbid")
    workflow_version_id: Optional[int] = None
    workflow_id: Optional[int] = None
    parameters: Optional[dict] = None
    cog_ids: Optional[list[int]] = []
    parent_folder_id: Optional[int] = None
    idempotency_key: str = Field(min_length=1, max_length=255)
    service: str = Field(min_length=1, max_length=64)


def _max_body_bytes() -> int:
    try:
        v = _platform_settings.get_setting("stacks.obo.max_body_bytes")
        return int(v) if isinstance(v, int) and v > 0 else 1024 * 1024
    except Exception:  # noqa: BLE001 — a settings read failure keeps the default
        return 1024 * 1024


def _obo_enabled_setting(db: Session) -> bool:
    """Platform switch ``stacks.obo_enabled`` (default True; 2b-9)."""
    try:
        return bool(_platform_settings.get_setting("stacks.obo_enabled", db=db))
    except Exception:  # noqa: BLE001
        return True


def _stack_obo_config(db: Session, stack) -> Optional[dict]:
    """The stack's ``on_behalf_of`` map read from the DB on EVERY call (2b-3):
    never cached, so an allowlist emptied after a token was minted takes
    effect immediately."""
    cfg = stack.caller_identity_config
    if not isinstance(cfg, dict):
        return None
    obo = cfg.get("on_behalf_of")
    return obo if isinstance(obo, dict) else None


def _require_stack_obo_credentials(
        request: Request,
        authorization: Optional[str] = Header(None),
        obo_header: Optional[str] = Header(None, alias="X-MOD-On-Behalf-Of"),
        db: Session = Depends(get_db),
):
    """The dedicated credential pair for this endpoint (never any shared
    auth funnel). Returns a context dict instead of raising on a bad token,
    so the route's ``finally`` can audit EVERY outcome (2b-6) with
    ``user_id=null`` for a signature failure; the route then answers 401.

    (a) identity token: ``mod-stack-identity-v1``, ``stack_id`` claim pinned
    to the PATH id, stack live in the CALLER's tenant (the tenant pin comes
    from the DB row, 2b-2);
    (b) OBO token: ``verify_stack_obo_token(expected_stack_id=path id)`` —
    aud ``stack-obo:<id>`` pinned, so a token minted for stack A refused on
    stack B's path, and ``mod-stack-identity-v1`` swapped into the OBO
    header is refused by typ (slice 3 verifiers, one generic 401).
    """
    ctx = {"denial": None, "stack": None, "claims": None, "jti": None}
    token_a = (authorization or "")[7:].strip() \
        if (authorization or "").lower().startswith("bearer ") else ""
    ident = verify_stack_identity_token(token_a, db=db) if token_a else None
    if ident is None:
        ctx["denial"] = "identity_token_invalid"
        return ctx
    # The stack row is resolved in the CALLER's tenant (from the verified
    # identity token): a foreign tenant's stack id is invisible -> 404, the
    # same cross-tenant rule as stack_call (never an existence oracle).
    # The stack row is resolved here (tenant-pinned to the VERIFIED identity
    # token's tenant) before any crud helper can run; no crud helper fits.
    # r5-lock-ok: dedicated OBO credential dependency
    stack = (db.query(models.PersistentStack)
             .filter(models.PersistentStack.id == _path_stack_id(request),
                     models.PersistentStack.tenant_id == ident.get("tenant_id"))
             .first())
    if stack is None or getattr(stack, "status", None) == "torn_down":
        ctx["denial"] = "stack_not_found"
        return ctx
    ctx["stack"] = stack
    if int(ident.get("stack_id", -1)) != int(stack.id):
        # A VALID identity token of a DIFFERENT stack: 403 (matrix 3) —
        # the caller proved it is some stack, just not this one.
        ctx["denial"] = "identity_wrong_stack"
        return ctx
    if not _obo_enabled_setting(db) or \
            (_stack_obo_config(db, stack) or {}).get("enabled") is not True:
        ctx["denial"] = "obo_not_enabled"
        return ctx
    claims = verify_stack_obo_token(obo_header or "", int(stack.id), db=db) \
        if obo_header else None
    if claims is None:
        ctx["denial"] = "obo_token_invalid"
        return ctx
    ctx["claims"] = claims
    ctx["jti"] = str(claims.get("jti") or "")[:64] or None
    return ctx


def _path_stack_id(request: Request) -> int:
    """The {stack_id} path param of this route (for the dependency, which
    FastAPI calls before the handler sees its own kwargs)."""
    import re
    m = re.search(r"/stacks/(\d+)/on-behalf-of", request.url.path or "")
    return int(m.group(1)) if m else -1


_BUCKET_LOCK = threading.Lock()
_BUCKET: dict = {}


def _rate_ok(db: Session, stack_id: int, user_id: Optional[int]) -> bool:
    """In-process token bucket per minute keyed on (stack, user) — the
    circuit-breaker limits of 2b-4. ``check_api_rate_limits`` keys on
    tenant/plan/api-key only (design U-4: it cannot key on the pair), so a
    small bucket lives here. Generous defaults, admin-tunable settings;
    NOT a product quantity cap."""
    try:
        per_stack = int(_platform_settings.get_setting(
            "stacks.obo.rate_per_min_per_stack", db=db))
        per_user = int(_platform_settings.get_setting(
            "stacks.obo.rate_per_min_per_user", db=db))
    except Exception:  # noqa: BLE001 — defaults keep the breaker generous
        per_stack, per_user = 600, 120
    now = time.monotonic()
    with _BUCKET_LOCK:
        for key, cap in (((("stack", stack_id)), per_stack),
                        (("user", user_id), per_user)):
            dq = _BUCKET.setdefault(key, [])
            while dq and now - dq[0] > 60.0:
                dq.pop(0)
        if any(len(_BUCKET[k]) >= c for k, c in
               ((("stack", stack_id), per_stack), (("user", user_id), per_user))):
            return False
        _BUCKET[("stack", stack_id)].append(now)
        if user_id is not None:
            _BUCKET[("user", user_id)].append(now)
    return True


def _request_hash(body: dict) -> str:
    return hashlib.sha256(json.dumps(
        body, sort_keys=True, separators=(",", ":"), default=str
    ).encode()).hexdigest()


def _jti_row(db: Session, stack_id: int, jti: str):
    if not jti:
        return None
    # The jti-burn table is owned by this router (slice 4); no crud helper.
    # r5-lock-ok: stack_obo_token_uses lookup owned by this router
    return (db.query(models.StackOboTokenUse)
            .filter(models.StackOboTokenUse.stack_id == stack_id,
                    models.StackOboTokenUse.jti == jti)
            .first())


def _burn_jti(db: Session, tenant_id: int, stack_id: int, jti: str,
              req_hash: str, run_id: Optional[int]) -> None:
    """FIX-OBO-DEVICE-REVIEW-FINDINGS-113 (F-5): the burn INSERT sits inside
    its OWN savepoint, so a concurrent UNIQUE(stack_id, jti) collision (two
    requests burning the SAME jti after trigger_workflow_run started a run for
    each) poisons ONLY the failed INSERT — pre-fix the bare add+commit raised
    IntegrityError all the way to a 500 with the run already started and the
    jti left UNBURNED. A collision means the OTHER request burned it: same
    posture as the refresh claim's lost race, so swallow it and keep the
    transaction usable for the caller's later writes (run stamping, audit)."""
    try:
        with db.begin_nested():
            db.add(models.StackOboTokenUse(
                tenant_id=tenant_id, stack_id=stack_id, jti=jti,
                request_hash=req_hash, workflow_run_id=run_id))
            db.flush()
    except IntegrityError:
        # The lost race: another request already burned this (stack_id, jti).
        # The savepoint rolled the failed INSERT back; the row exists, so the
        # burn's contract holds — nothing left to do.
        pass


def _update_burn(db: Session, row, run_id: int) -> None:
    row.workflow_run_id = run_id
    db.commit()


def _audit(db: Session, *, tenant_id: Optional[int], acting_user_id: Optional[int],
           stack_id: Optional[int], service: Optional[str],
           workflow_id: Optional[int], workflow_version_id: Optional[int],
           run_id: Optional[int], result: str, jti: Optional[str],
           idem_hash: Optional[str]) -> bool:
    """2b-6 audit row. Returns False when the write FAILED — the route then
    refuses (Q-4 = A: OBO fails CLOSED; unlike plain stack_call, which must
    never break the call)."""
    try:
        db.add(models.AuditEvent(
            tenant_id=tenant_id, user_id=acting_user_id,
            event_name="stack_obo_run",
            details={
                "stack_id": stack_id, "service": service,
                "acting_user_id": acting_user_id,
                "workflow_id": workflow_id,
                "workflow_version_id": workflow_version_id,
                "run_id": run_id, "result": result, "jti": jti,
                "idempotency_key_hash": idem_hash,
                "remote_ip_class": "stack",
            },
        ))
        db.commit()
        return True
    except Exception:  # noqa: BLE001 — the caller decides (fail closed here)
        db.rollback()
        return False


class StackOboRunOut(BaseModel):
    workflow_run_id: Optional[int] = None
    initiated_by_stack: Dict[str, Any]
    acting_user_id: Optional[int] = None
    idempotent_replay: bool = False


def _subject_eligibility(db: Session, claims: dict, user, deny) -> None:
    """FIX-OBO-REFRESH-REVIEW-1129 (I-2) — the subject's use-time eligibility
    checks in ONE helper BOTH OBO routes call: the terms/outside-collaborator
    gate for the key owner (`_enforce_external_gate_for_key_owner`, the run
    route's call at the same place) and, for an ``api_key`` subject, the key
    row's lookup + expiry/revocation/owner re-check.

    Evaluated from STORED state (the DB rows), so the refresh route gets the
    SAME checks at refresh time that the run route does at use time — a
    terms-gated user or a revoked/expired/soft-deleted key cannot keep a
    delegation alive by refreshing. The run route's behaviour is UNCHANGED:
    same deny reasons, same details, and the gate's own HTTPException (with
    its X-Error-Code header) propagates verbatim, exactly as the inline
    block did before.

    N-2 (REVIEW-OBO-MINT-FIX-1129): the lookup carries
    ``ApiKey.deleted_at.is_(None)`` like ``crud/api_key_cud.py`` does — a
    soft-deleted (revoked) key is invisible, so both routes 403 on it."""
    _enforce_external_gate_for_key_owner(db, user, None, True)
    if claims.get("sub_kind") != "api_key":
        return
    key_id = claims.get("key_id")
    # The OBO claim carries the key_id (not the key material); looked up by
    # id for the expiry/revocation re-check only.
    # r5-lock-ok: api-key expiry re-check by claim key_id (shared helper)
    key_row = (db.query(models.ApiKey)
               .filter(models.ApiKey.id == key_id,
                       models.ApiKey.deleted_at.is_(None)).first()) \
        if key_id is not None else None
    if key_row is None or key_row.user_id != user.id:
        deny("user_not_permitted", 403, "user_not_permitted")
    try:
        _check_api_key_expiry(db, key_row)
    except HTTPException:
        deny("key_expired", 403, "user_not_permitted")


def _disallowed_parameter_names(obo_cfg: dict, workflow_id: int,
                                parameters: Optional[dict]) -> list:
    """Names in ``parameters`` that the opt-in does not allow for this
    workflow. ``obo_cfg['allowed_parameter_names']`` is
    ``{"<workflow_id>": ["NAME", ...]}``. Fails CLOSED: a missing map, a
    missing/non-list entry for the workflow, or an empty list allows nothing.
    Names match exactly (case-sensitive)."""
    if not parameters:
        return []
    amap = obo_cfg.get("allowed_parameter_names")
    entry = amap.get(str(int(workflow_id))) if isinstance(amap, dict) else None
    ok = {n for n in entry if isinstance(n, str)} \
        if isinstance(entry, list) else set()
    return sorted(str(k) for k in parameters if k not in ok)


@router.post("/{stack_id}/on-behalf-of/runs", summary="Start a run for the user (OBO)",
             status_code=202, response_model=StackOboRunOut)
async def stack_obo_run(
        stack_id: int,
        request: Request,
        body: StackOboRunRequest,
        db: Session = Depends(get_db),
        creds: dict = Depends(_require_stack_obo_credentials),
):
    """Start a workflow run AS the user the stack was minted for.

    Order of checks (design 2b): opt-in switches -> body size -> shape
    (pydantic) -> the two tokens -> subject eligibility -> the acting user
    re-validated at USE time (row exists, ACTIVE, SAME TENANT as the stack's
    DB row, external-collaborator gate) -> tenant-scoped version lookup
    (foreign id = 404) -> allowlist (403 ``workflow_not_allowed``) -> rate
    limit -> jti burn / idempotency -> ``trigger_workflow_run`` with the
    acting user as ``current_user`` -> stamp ``initiated_by_stack_id``/
    ``_service`` on the new run. Audit in a ``finally`` on EVERY outcome;
    a failed audit write REFUSES the call (Q-4).
    """
    claims = creds["claims"]
    stack = creds["stack"]
    jti = creds["jti"]
    # The BackgroundTasks the run route queues start_workflow_execution on
    # (queue flag OFF). Module-level `_work` creates it locally, so it is
    # handed back here and attached to the 202 below — FIX-OBO-RUN-NEVER-STARTS.
    obo_bg: list = [None]
    result = {"outcome": "error:500", "run_id": None, "replay": False,
              "workflow_id": None, "version_id": None, "user_id": None,
              "idem_hash": None}

    async def _work() -> dict:

        def deny(reason: str, status: int, detail: Optional[str] = None):
            result["outcome"] = f"denied:{reason}"
            raise HTTPException(status_code=status,
                                detail=detail or GENERIC_401)

        if creds["denial"]:
            reason = creds["denial"]
            if reason == "stack_not_found":
                deny("stack_not_found", 404, "Persistent stack not found")
            if reason == "obo_not_enabled":
                deny("obo_not_enabled", 403, "on-behalf-of is not enabled")
            if reason == "identity_wrong_stack":
                deny("identity_wrong_stack", 403, GENERIC_401)
            deny("bad_credentials", 401, GENERIC_401)

        # body size cap (413) — `parameters` is the oversized field
        raw = json.dumps(body.parameters, default=str) \
            if body.parameters is not None else ""
        if len(raw.encode()) > _max_body_bytes():
            deny("body_too_large", 413, "Request body too large")

        if not (body.workflow_version_id or body.workflow_id):
            deny("missing_workflow_ref", 422,
                 "workflow_version_id or workflow_id is required")

        # subject eligibility (2b-8): the OBO verifier already refused a
        # service sub_kind; the ACTING user row must not be a service account.
        sub = str(claims.get("sub") or "")
        if body.service != (claims.get("service") or body.service):
            deny("service_mismatch", 403, GENERIC_401)
        if not sub.startswith("user:"):
            deny("subject_not_eligible", 403, "subject_not_eligible")
        try:
            user_id = int(sub.split(":", 1)[1])
        except ValueError:
            deny("subject_not_eligible", 403, "subject_not_eligible")
        # The acting subject is resolved from the VERIFIED OBO token's sub
        # claim — a use-time re-check, not a route lookup.
        # r5-lock-ok: use-time subject re-check from the verified token
        user = (db.query(models.User)
                .filter(models.User.id == user_id).first())
        if user is None or user.status != models.UserStatus.ACTIVE \
                or int(user.tenant_id) != int(stack.tenant_id):
            deny("user_not_permitted", 403, "user_not_permitted")
        if getattr(user, "is_service_account", False):
            deny("subject_not_eligible", 403, "subject_not_eligible")
        # FIX-OBO-REFRESH-REVIEW-1129 (I-2): the terms gate + the api-key
        # re-checks live in ONE shared helper (`_subject_eligibility` below)
        # that BOTH routes call — the run route's behaviour is unchanged
        # (same deny codes, same details), the refresh route now runs the
        # SAME checks against STORED state at refresh time.
        _subject_eligibility(db, claims, user, deny)

        # tenant-scoped lookup: the STACK's tenant from the DB row (2b-2)
        version_id = body.workflow_version_id
        if version_id is None:
            wf0 = get_workflow_by_id(db, workflow_id=body.workflow_id,
                                     tenant_id=stack.tenant_id)
            if wf0 is None:
                deny("workflow_not_found", 404, "Workflow version not found")
            version_id = wf0.latest_version_id
        db_version = get_workflow_version_by_id(
            db, version_id=version_id, tenant_id=stack.tenant_id)
        if db_version is None:
            deny("workflow_not_found", 404, "Workflow version not found")
        parent_workflow = get_workflow_by_id(
            db, workflow_id=db_version.workflow_id, tenant_id=stack.tenant_id)
        if parent_workflow is None:
            deny("workflow_not_found", 404, "Workflow version not found")
        result["workflow_id"] = int(db_version.workflow_id)
        result["version_id"] = int(version_id)
        result["user_id"] = int(user.id)

        # allowlist re-read from the DB (2b-3 / Q-2 = A)
        obo_cfg = _stack_obo_config(db, stack) or {}
        allowed = obo_cfg.get("allowed_workflow_ids")
        if not isinstance(allowed, list) or not allowed \
                or int(db_version.workflow_id) not in [int(a) for a in allowed]:
            deny("workflow_not_allowed", 403, "workflow_not_allowed")

        # OBO-ALLOWED-PARAMETER-NAMES (V:1.1.3): the run-start ``parameters``
        # become ``extra_variables`` and override ANY node variable (incl. the
        # Stack Service Call node's STACK_ID/SERVICE/METHOD/PATH). Only names
        # in this workflow's allowed_parameter_names list pass; no list for the
        # workflow (the default for every existing opt-in) = no parameters.
        bad = _disallowed_parameter_names(
            obo_cfg, int(db_version.workflow_id), body.parameters)
        if bad:
            deny("parameter_not_allowed", 422,
                 "parameter_not_allowed: " + ", ".join(bad[:10]))

        req_hash = _request_hash(body.model_dump())
        result["idem_hash"] = req_hash
        prior = _jti_row(db, int(stack.id), jti or "")
        if prior is not None:
            if prior.request_hash != req_hash:
                deny("idempotency_conflict", 409,
                     "This OBO token was already used with a different body.")
            if prior.workflow_run_id is None:
                deny("idempotency_in_progress", 409,
                     "A request with this token is still being created.")
            result["outcome"] = "replay"
            result["run_id"] = int(prior.workflow_run_id)
            result["replay"] = True
            return {"workflow_run_id": int(prior.workflow_run_id),
                    "idempotent_replay": True}

        if not _rate_ok(db, int(stack.id), int(user.id)):
            deny("rate_limited", 429, "Too many on-behalf-of calls")

        run_request = schemas.WorkflowRunRequest(
            cog_ids=body.cog_ids or [],
            parent_folder_id=body.parent_folder_id,
            extra_variables=body.parameters or None,
            idempotency_key=body.idempotency_key,
        )
        from starlette.background import BackgroundTasks
        bg = BackgroundTasks()
        obo_bg[0] = bg
        resp = trigger_workflow_run(
            version_id=int(version_id), run_request=run_request,
            background_tasks=bg, db=db, current_user=user,
            idempotency_key_header=body.idempotency_key,
        )
        if isinstance(resp, dict) and resp.get("workflow_run_id"):
            run_id = int(resp["workflow_run_id"])
        elif isinstance(resp, dict) and resp.get("id"):
            run_id = int(resp["id"])
        else:
            run_id = None
        result["run_id"] = run_id
        result["outcome"] = "started"
        if run_id is not None:
            _burn_jti(db, int(stack.tenant_id), int(stack.id), jti or "",
                      req_hash, run_id)
            # Stamp the initiator columns (slice 3) on the run the run
            # route just created; no crud helper writes them.
            # r5-lock-ok: initiated_by_stack stamping on the fresh run
            run_row = (db.query(models.WorkflowRun)
                       .filter(models.WorkflowRun.id == run_id).first())
            if run_row is not None:
                run_row.initiated_by_stack_id = int(stack.id)
                run_row.initiated_by_stack_service = body.service
                db.commit()
        return {
            "workflow_run_id": run_id,
            "initiated_by_stack": {"stack_id": int(stack.id),
                                    "service": body.service},
            "acting_user_id": int(user.id),
            "idempotent_replay": bool(result["replay"]),
        }

    outcome = "error:500"
    try:
        try:
            payload = await _work()
        except HTTPException as exc:
            if result["outcome"].startswith("denied:"):
                outcome = f"denied:{result['outcome'].split(':', 1)[1]}"
            else:
                outcome = f"error:{exc.status_code}"
            audited = _audit(
                db, tenant_id=(stack.tenant_id if stack else None),
                acting_user_id=result["user_id"],
                stack_id=(stack.id if stack else stack_id),
                service=body.service, workflow_id=result["workflow_id"],
                workflow_version_id=result["version_id"], run_id=None,
                result=outcome, jti=jti, idem_hash=result["idem_hash"])
            if not audited:
                raise HTTPException(
                    status_code=500,
                    detail="On-behalf-of call refused: audit could not be "
                           "written (fail closed)")
            raise
    finally:
        if result["outcome"] in ("started", "replay"):
            outcome = result["outcome"]
            ok = _audit(
                db, tenant_id=stack.tenant_id if stack else None,
                acting_user_id=result["user_id"],
                stack_id=(stack.id if stack else stack_id),
                service=body.service, workflow_id=result["workflow_id"],
                workflow_version_id=result["version_id"],
                run_id=result["run_id"], result=outcome, jti=jti,
                idem_hash=result["idem_hash"])
            if not ok:
                raise HTTPException(
                    status_code=500,
                    detail="On-behalf-of call refused: audit could not be "
                           "written (fail closed)")
        elif outcome == "error:500":
            _audit(db, tenant_id=stack.tenant_id if stack else None,
                   acting_user_id=result["user_id"],
                   stack_id=(stack.id if stack else stack_id),
                   service=body.service, workflow_id=result["workflow_id"],
                   workflow_version_id=result["version_id"], run_id=None,
                   result="error:500", jti=jti, idem_hash=result["idem_hash"])
    # FIX-OBO-RUN-NEVER-STARTS-1129: the run route queues
    # start_workflow_execution on the BackgroundTasks we handed it
    # (workflows.py:2731, the DEFAULT branch when
    # orchestration_via_queue_enabled() is False). That object was created
    # locally in _work() and thrown away here, so with the default setting the
    # OBO run was created and counted but NEVER started. Attach it to the 202
    # (starlette Response honours background=). The idempotent-replay path
    # returns from _work() BEFORE bg is created, so obo_bg[0] is still None
    # there: a replay carries no background task and cannot start the run
    # again. With the queue flag ON the run is enqueued in-DB instead and bg
    # stays EMPTY (non-None), so the response carries an empty BackgroundTasks.
    return JSONResponse(status_code=202, content=payload,
                        background=obo_bg[0])


# ---------------------------------------------------------------------------
# BUILD-OBO-REFRESH-ROUTE-1129 — POST /v1/stacks/{stack_id}/on-behalf-of/refresh
# ON THIS ROUTER (no new router, no new manifest row). A stack whose caller
# delegation token has EXPIRED (the 120 s window lapsed while the human was
# away) asks MOD to trade it for a fresh one. The refresh is NOT a longer
# token: it mints an ordinary mod-stack-obo-v1 token (same typ, same aud pin,
# same 120 s TTL cap) that the run route above already accepts, and the CHAIN
# is what bounds the whole delegation (design sections 4/6, OQ-1..OQ-5 at the
# recommended defaults):
#
#   both credentials, same two-factor as the run route (OQ-2 = A) — the
#     dedicated dependency below is SHARED by both routes;
#   the old token may be expired by at most the grace, hard-capped at
#     STACK_OBO_REFRESH_MAX_GRACE_SECONDS inside the verifier (OQ-1 = A);
#   the old jti is BURNED: if it was already used for a run it is burned
#     already (a stack that started a run and then lost the token can still
#     refresh once); otherwise the refresh burns it here, so the old token
#     can never be replayed afterwards;
#   one refresh per old jti — UNIQUE(stack_id, old_jti) in
#     stack_obo_refreshes is the replay gate (403, OQ-4 = A);
#   the total window is measured from the ORIGINAL iat carried in the token
#     (`origin_iat`, copied forward, OQ-5 = A) against
#     stacks.obo.refresh_max_total_seconds, and refreshes per chain against
#     stacks.obo.refresh_max_count (OQ-3 = A, registry settings, admin-
#     tunable, never env);
#   stack/service/audience/sub are copied VERBATIM from the old token — the
#     refresh never widens a delegation (no new sub, no new service, no new
#     audience);
#   refused 403 the moment the platform switch is off, the stack's opt-in is
#     off, or the subject user is not ACTIVE / not the stack's tenant;
#   its OWN rate bucket (refreshes per minute per stack + per acting user);
#   an audit row per refresh (event `stack_obo_refresh`, fields below) and
#     the MINT IS FAIL-CLOSED: no token is returned when the audit row
#     cannot be written (same rule as the run route's Q-4 = A).
#
# The token is never logged — stack id and jti only.
# ---------------------------------------------------------------------------


def _require_stack_obo_credentials_refresh(
        request: Request,
        authorization: Optional[str] = Header(None),
        obo_header: Optional[str] = Header(None, alias="X-MOD-On-Behalf-Of"),
        db: Session = Depends(get_db),
):
    """The refresh route's credential pair — the SAME two-factor shape as the
    run route (OQ-2 = A): (a) the stack identity bearer, (b) the OLD OBO
    token in ``X-MOD-On-Behalf-Of``, verified with the grace by
    ``verify_stack_obo_token_for_refresh`` (the run route's verifier stays
    strict: the same expired token is refused THERE, matrix item below).

    Kept as its own dependency (not a shared funnel) because the ONLY
    difference is the grace verifier; the identity/tenant/opt-in checks are
    the same rules, and the context dict shape matches so the route's audit
    ``finally`` works the same way. Returns a context dict instead of
    raising, so every outcome is auditable (2b-6)."""
    ctx = {"denial": None, "stack": None, "claims": None, "jti": None}
    token_a = (authorization or "")[7:].strip() \
        if (authorization or "").lower().startswith("bearer ") else ""
    ident = verify_stack_identity_token(token_a, db=db) if token_a else None
    if ident is None:
        ctx["denial"] = "identity_token_invalid"
        return ctx
    # r5-lock-ok: dedicated refresh credential dependency
    stack = (db.query(models.PersistentStack)
             .filter(models.PersistentStack.id == _path_stack_id(request),
                     models.PersistentStack.tenant_id == ident.get("tenant_id"))
             .first())
    if stack is None or getattr(stack, "status", None) == "torn_down":
        ctx["denial"] = "stack_not_found"
        return ctx
    ctx["stack"] = stack
    if int(ident.get("stack_id", -1)) != int(stack.id):
        ctx["denial"] = "identity_wrong_stack"
        return ctx
    if not _obo_enabled_setting(db) or \
            (_stack_obo_config(db, stack) or {}).get("enabled") is not True:
        ctx["denial"] = "obo_not_enabled"
        return ctx
    claims = verify_stack_obo_token_for_refresh(
        obo_header or "", int(stack.id), _refresh_grace_seconds(db), db=db) \
        if obo_header else None
    if claims is None:
        ctx["denial"] = "obo_token_invalid"
        return ctx
    ctx["claims"] = claims
    ctx["jti"] = str(claims.get("jti") or "")[:64] or None
    return ctx


def _refresh_grace_seconds(db: Session) -> int:
    """FIX-OBO-REFRESH-REVIEW-1129 (I-1): the grace IS the admin-tunable
    registry setting ``stacks.obo.refresh_grace_seconds`` (default 900).
    A non-int read falls back to the default; the CODE ceiling is the hard
    cap ``STACK_OBO_REFRESH_MAX_GRACE_SECONDS`` — a setting above it is
    clamped down, so an admin can tighten the grace but never widen it
    (the verifier clamps again, so the cap holds on every path)."""
    try:
        g = int(_platform_settings.get_setting(
            "stacks.obo.refresh_grace_seconds", db=db))
    except Exception:  # noqa: BLE001 — default, never unlimited
        g = STACK_OBO_REFRESH_MAX_GRACE_SECONDS
    if g < 0:
        g = STACK_OBO_REFRESH_MAX_GRACE_SECONDS
    return min(g, STACK_OBO_REFRESH_MAX_GRACE_SECONDS)


def _refresh_limits(db: Session) -> tuple:
    """(total chain seconds, max refreshes) — OQ-3 = A: registry settings,
    admin-tunable, never env. Defaults keep the bound sane; a non-int read
    falls back to the default, never to 'unlimited'."""
    try:
        total = int(_platform_settings.get_setting(
            "stacks.obo.refresh_max_total_seconds", db=db))
    except Exception:  # noqa: BLE001 — defaults, never unlimited
        total = 900
    try:
        count = int(_platform_settings.get_setting(
            "stacks.obo.refresh_max_count", db=db))
    except Exception:  # noqa: BLE001
        count = 5
    return max(1, total), max(0, count)


def _refresh_rate_ok(db: Session, stack_id: int,
                     user_id: Optional[int]) -> bool:
    """The refresh route's OWN bucket (separate keys from the run route's),
    same in-process token-bucket shape and the same circuit-breaker wording:
    not a product cap."""
    try:
        per_stack = int(_platform_settings.get_setting(
            "stacks.obo.refresh_rate_per_min_per_stack", db=db))
        per_user = int(_platform_settings.get_setting(
            "stacks.obo.refresh_rate_per_min_per_user", db=db))
    except Exception:  # noqa: BLE001 — generous defaults
        per_stack, per_user = 60, 30
    now = time.monotonic()
    with _BUCKET_LOCK:
        for key, cap in ((("refresh", "stack", stack_id), per_stack),
                         (("refresh", "user", user_id), per_user)):
            dq = _BUCKET.setdefault(key, [])
            while dq and now - dq[0] > 60.0:
                dq.pop(0)
        if any(len(_BUCKET[k]) >= c for k, c in
               ((("refresh", "stack", stack_id), per_stack),
                (("refresh", "user", user_id), per_user))):
            return False
        _BUCKET[("refresh", "stack", stack_id)].append(now)
        if user_id is not None:
            _BUCKET[("refresh", "user", user_id)].append(now)
    return True


def _refresh_row(db: Session, stack_id: int, old_jti: str):
    if not old_jti:
        return None
    # r5-lock-ok: stack_obo_refreshes lookup owned by this router
    return (db.query(models.StackOboRefresh)
            .filter(models.StackOboRefresh.stack_id == stack_id,
                    models.StackOboRefresh.old_jti == old_jti)
            .first())


def _chain_origin_jti(db: Session, stack_id: int, jti: str) -> Optional[str]:
    """FIX-OBO-REFRESH-REVIEW-1129 (I-5): the chain's identity is the ORIGINAL
    token's jti. A token that is itself the OUTPUT of a refresh inherits that
    row's ``chain_origin_jti``; a token never seen as a refresh output IS the
    origin (its own jti). Never trusts a token claim for this — the LEDGER
    decides, same rule as the depth count."""
    # r5-lock-ok: stack_obo_refreshes ledger lookup owned by this router
    row = (db.query(models.StackOboRefresh)
           .filter(models.StackOboRefresh.stack_id == stack_id,
                   models.StackOboRefresh.new_jti == jti)
           .first()) if jti else None
    if row is not None and row.chain_origin_jti:
        return row.chain_origin_jti
    return jti or None


def _refresh_depth(db: Session, stack_id: int, origin_jti: Optional[str]) -> int:
    """Refreshes already in THIS chain: rows whose carried ORIGIN JTI matches
    the chain's (the chain identity), counted — never trusting a token's own
    depth claim.

    FIX-OBO-REFRESH-REVIEW-1129 (I-5): keyed on the origin jti, not
    ``(stack_id, origin_iat)`` seconds — two chains minted in the same second
    used to share one bucket (one chain got fewer refreshes than configured).
    The count semantics (cap per chain) are unchanged."""
    if not origin_jti:
        return 0
    # r5-lock-ok: chain depth counted from the ledger, not from the token
    rows = (db.query(models.StackOboRefresh)
            .filter(models.StackOboRefresh.stack_id == stack_id,
                    models.StackOboRefresh.chain_origin_jti == origin_jti)
            .all())
    return len(rows)


def _burn_old_jti_on_refresh(db: Session, tenant_id: int, stack_id: int,
                             jti: str, req_hash: str) -> None:
    """The refresh burns the old jti when it was NOT already burned (design
    section 4: the old token must be consumed — a run already used it, or
    THIS refresh consumes it). Idempotent: an existing row is left alone."""
    if _jti_row(db, stack_id, jti) is not None:
        return
    _burn_jti(db, tenant_id, stack_id, jti, req_hash, None)


class StackOboRefreshRequest(BaseModel):
    """POST body. ``service`` must match the OLD token's service verbatim
    (the refresh never re-points a delegation at another service)."""
    model_config = ConfigDict(extra="forbid")
    service: str = Field(min_length=1, max_length=64)


class StackOboRefreshOut(BaseModel):
    obo_token: str
    expires_in: int
    stack_id: int
    acting_user_id: Optional[int] = None
    chain_depth: int
    service: str


def _audit_refresh(db: Session, *, tenant_id: Optional[int],
                   acting_user_id: Optional[int], stack_id: Optional[int],
                   service: Optional[str], result: str,
                   old_jti: Optional[str], new_jti: Optional[str],
                   chain_origin_iat: Optional[int],
                   chain_depth: Optional[int]) -> bool:
    """The refresh route's audit row (event ``stack_obo_refresh``, fields per
    the design): stack id, the TWO jtis, service, acting user, the chain
    bookkeeping and the outcome. NO token text anywhere — jtis only, same
    rule as the run route's audit. Returns False when the write FAILED: the
    route then refuses and, on a success path, WITHHOLDS the minted token
    (the refresh mint is FAIL-CLOSED)."""
    try:
        db.add(models.AuditEvent(
            tenant_id=tenant_id, user_id=acting_user_id,
            event_name="stack_obo_refresh",
            details={
                "stack_id": stack_id, "service": service,
                "acting_user_id": acting_user_id,
                "old_jti": old_jti, "new_jti": new_jti,
                "chain_origin_iat": chain_origin_iat,
                "chain_depth": chain_depth, "result": result,
                "remote_ip_class": "stack",
            },
        ))
        db.commit()
        return True
    except Exception:  # noqa: BLE001 — the caller decides (fail closed here)
        db.rollback()
        return False


@router.post("/{stack_id}/on-behalf-of/refresh",
             summary="Trade an expired OBO token for a fresh one",
             status_code=200, response_model=StackOboRefreshOut)
async def stack_obo_refresh(
        stack_id: int,
        request: Request,
        body: StackOboRefreshRequest,
        db: Session = Depends(get_db),
        creds: dict = Depends(_require_stack_obo_credentials_refresh),
):
    """Refresh an expired delegation token for the SAME stack/user/service.

    Order (design 4/6): the two credentials (the refresh's OWN dependency,
    same two-factor shape as the run route, OQ-2 = A — the old token is
    verified THERE with the grace by ``verify_stack_obo_token_for_refresh``,
    while the run route's own verifier still refuses the same expired token)
    -> opt-in switches (403) -> subject eligibility (ACTIVE, same tenant,
    not a service account) -> service copied verbatim -> chain bookkeeping
    from the LEDGER (replay of the same old jti 403, chain seconds from
    ``origin_iat``, chain count) -> the refresh's own rate bucket -> burn
    the old jti -> MINT -> audit; the mint is FAIL-CLOSED: when the audit
    row cannot be written the token is NOT returned (500).
    """
    claims = creds["claims"]
    stack = creds["stack"]
    jti = creds["jti"]
    result = {"outcome": "error:500", "depth": None, "user_id": None,
              "new_jti": None, "origin_iat": None}

    async def _work() -> dict:

        def deny(reason: str, status: int, detail: Optional[str] = None):
            result["outcome"] = f"denied:{reason}"
            raise HTTPException(status_code=status,
                                detail=detail or GENERIC_401)

        if creds["denial"]:
            reason = creds["denial"]
            if reason == "stack_not_found":
                deny("stack_not_found", 404, "Persistent stack not found")
            if reason == "obo_not_enabled":
                deny("obo_not_enabled", 403, "on-behalf-of is not enabled")
            if reason == "identity_wrong_stack":
                deny("identity_wrong_stack", 403, GENERIC_401)
            deny("bad_credentials", 401, GENERIC_401)

        # The refresh's OWN dependency already verified the old token with
        # the grace (OQ-1 = A: the grace lives only on this path; the run
        # route's verifier refuses the SAME expired token, matrix item below).
        sub = str(claims.get("sub") or "")
        if body.service != (claims.get("service") or body.service):
            deny("service_mismatch", 403, GENERIC_401)
        if not sub.startswith("user:"):
            deny("subject_not_eligible", 403, "subject_not_eligible")
        try:
            user_id = int(sub.split(":", 1)[1])
        except ValueError:
            deny("subject_not_eligible", 403, "subject_not_eligible")
        # r5-lock-ok: use-time subject re-check from the verified token
        user = (db.query(models.User)
                .filter(models.User.id == user_id).first())
        if (user is None or user.status != models.UserStatus.ACTIVE
                or int(user.tenant_id) != int(stack.tenant_id)):
            deny("user_not_permitted", 403, "user_not_permitted")
        if getattr(user, "is_service_account", False):
            deny("subject_not_eligible", 403, "subject_not_eligible")
        result["user_id"] = int(user.id)
        # FIX-OBO-REFRESH-REVIEW-1129 (I-2) + N-5: the refresh performs the
        # SAME eligibility checks the RUN route does at use time, evaluated
        # from STORED state at refresh time (terms gate + the api_key key-row
        # expiry/revocation/owner re-check), through the ONE shared helper.
        _subject_eligibility(db, claims, user, deny)

        # chain bookkeeping, all from the LEDGER + the token's origin claim
        old_jti = jti or ""
        prior = _refresh_row(db, int(stack.id), old_jti)
        if prior is not None:
            # one refresh per old jti: the cheap read-first check (the atomic
            # claim below is the real gate, this read only answers early).
            deny("refresh_replay", 403,
                 "This OBO token was already refreshed.")
        origin_iat = claims.get("origin_iat")
        if origin_iat is None:
            # a plain (never refreshed) token: its own iat is the origin
            # (OQ-5 = A — the claim exists only on refreshed tokens).
            origin_iat = claims.get("iat")
        try:
            origin_iat = int(origin_iat)
        except (TypeError, ValueError):
            deny("chain_origin_unknown", 403, GENERIC_401)
        total_s, max_count = _refresh_limits(db)
        # FIX-OBO-DEVICE-REVIEW-FINDINGS-113 (F-4, defensive reorder): the
        # chain identity and the DEPTH cap are resolved BEFORE the window
        # deny, so a chain that is BOTH expired AND over-deep answers with the
        # depth refusal — the chain's identity is what the window is measured
        # against, and a chain already over the count cap must never be
        # reported as merely expired. Detail strings stay byte-identical
        # (test_stack_obo_refresh_1129.py asserts the window string verbatim).
        origin_jti = _chain_origin_jti(db, int(stack.id), old_jti) or old_jti
        depth = _refresh_depth(db, int(stack.id), origin_jti)
        if depth >= max_count:
            deny("chain_too_long", 403,
                 "The delegation chain exceeded its refresh count.")
        now = int(time.time())
        if now - origin_iat > total_s:
            deny("chain_expired", 403,
                 "The delegation chain exceeded its window.")

        if not _refresh_rate_ok(db, int(stack.id), int(user.id)):
            deny("rate_limited", 429, "Too many on-behalf-of refreshes")

        # FIX-OBO-REFRESH-REVIEW-1129 (I-4): the one-refresh-per-old-jti gate
        # is ATOMIC. The CLAIM row (old_jti + the stack) is INSERTed BEFORE
        # anything is minted or burned; UNIQUE(stack_id, old_jti) is the gate,
        # so two simultaneous refreshes of the SAME old token cannot both
        # pass — the loser takes the IntegrityError and is refused with the
        # SAME replay error the sequential replay gets. The read above is only
        # an early answer; a lost race here is the same refusal.
        req_hash = _request_hash({"stack_id": int(stack.id),
                                  "service": body.service,
                                  "old_jti": old_jti})
        claim = models.StackOboRefresh(
            tenant_id=int(stack.tenant_id), stack_id=int(stack.id),
            old_jti=old_jti, new_jti="",
            service=str(claims.get("service") or ""),
            sub=str(claims.get("sub") or ""),
            chain_origin_iat=origin_iat,
            chain_origin_jti=origin_jti,
            chain_depth=depth + 1)
        try:
            # the INSERT runs inside its OWN savepoint: a UNIQUE collision
            # poisons ONLY the failed claim, never the route's other writes
            # (same rule as record_invocation_billing's caller transaction).
            with db.begin_nested():
                db.add(claim)
                db.flush()
        except IntegrityError:
            # The lost race: another refresh of this old jti already claimed
            # it (UNIQUE(stack_id, old_jti)). The savepoint above already
            # rolled back the failed claim; refuse like a sequential replay.
            deny("refresh_replay", 403,
                 "This OBO token was already refreshed.")
        db.commit()

        # burn the OLD token AFTER the claim (the claim is what makes the
        # refresh single-use; the burn stays for the run route's replay
        # semantics: a run with the old token afterwards hits the burn table).
        _burn_old_jti_on_refresh(db, int(stack.tenant_id), int(stack.id),
                                 old_jti, req_hash)

        new_token = mint_stack_obo_refresh_token(
            stack_id=int(stack.id), tenant_id=int(stack.tenant_id),
            sub=str(claims.get("sub") or ""),
            sub_kind=str(claims.get("sub_kind") or ""),
            service=str(claims.get("service") or ""),
            method="POST", path="/stacks/on-behalf-of/refresh",
            body=b"{}", on_behalf_of=_stack_obo_config(db, stack),
            origin_iat=origin_iat,
            # FIX-OBO-REFRESH-REVIEW-1129 (I-3): mirror f250e54f52 — an api_key
            # subject's key ROW ID is copied forward so the refreshed token
            # passes the run route's api-key re-check; a user subject never
            # carries one.
            key_id=claims.get("key_id"),
        )
        new_claims = verify_stack_obo_token_for_refresh(
            new_token, int(stack.id), _refresh_grace_seconds(db), db=db)
        new_jti = str((new_claims or {}).get("jti") or "")[:64] or None
        result.update(outcome="refreshed", depth=depth + 1,
                      new_jti=new_jti, origin_iat=origin_iat)
        # the CLAIM row written above is this refresh's ledger row: stamp the
        # new jti on it (one row per refresh, UNIQUE(stack_id, old_jti)).
        claim.new_jti = new_jti or ""
        db.commit()
        # N-6: `expires_in` is the MINTED token's actual delta, not the cap.
        _exp = int((new_claims or {}).get("exp") or 0)
        _iat = int((new_claims or {}).get("iat") or 0)
        return {"obo_token": new_token,
                "expires_in": max(1, _exp - _iat) if _exp and _iat
                    else STACK_OBO_TOKEN_MAX_TTL_SECONDS,
                "stack_id": int(stack.id),
                "acting_user_id": int(user.id),
                "chain_depth": depth + 1,
                "service": str(claims.get("service") or "")}

    outcome = "error:500"
    try:
        try:
            payload = await _work()
        except HTTPException as exc:
            if result["outcome"].startswith("denied:"):
                outcome = f"denied:{result['outcome'].split(':', 1)[1]}"
            else:
                outcome = f"error:{exc.status_code}"
            audited = _audit_refresh(
                db, tenant_id=(stack.tenant_id if stack else None),
                acting_user_id=result["user_id"],
                stack_id=(stack.id if stack else stack_id),
                service=body.service, result=outcome,
                old_jti=(creds["jti"] if creds["jti"] else jti),
                new_jti=result["new_jti"],
                chain_origin_iat=result["origin_iat"],
                chain_depth=result["depth"])
            if not audited:
                raise HTTPException(
                    status_code=500,
                    detail="On-behalf-of refresh refused: audit could not be "
                           "written (fail closed)")
            raise
    finally:
        if result["outcome"] == "refreshed":
            outcome = result["outcome"]
            ok = _audit_refresh(
                db, tenant_id=stack.tenant_id if stack else None,
                acting_user_id=result["user_id"],
                stack_id=(stack.id if stack else stack_id),
                service=body.service, result=outcome,
                old_jti=(creds["jti"] if creds["jti"] else jti),
                new_jti=result["new_jti"],
                chain_origin_iat=result["origin_iat"],
                chain_depth=result["depth"])
            if not ok:
                # FAIL CLOSED (the brief's rule): the mint already happened,
                # so WITHOUT the audit row the token is NOT returned.
                raise HTTPException(
                    status_code=500,
                    detail="On-behalf-of refresh refused: audit could not be "
                           "written (fail closed)")
        elif outcome == "error:500":
            _audit_refresh(
                db, tenant_id=stack.tenant_id if stack else None,
                acting_user_id=result["user_id"],
                stack_id=(stack.id if stack else stack_id),
                service=body.service, result="error:500",
                old_jti=(creds["jti"] if creds["jti"] else jti),
                new_jti=None, chain_origin_iat=None, chain_depth=None)
    return JSONResponse(status_code=200, content=payload)


# ---------------------------------------------------------------------------
# BUILD-REPORTBACK-PERSON-1129 — POST /v1/stacks/{stack_id}/on-behalf-of/report-back/runs
# (design DESIGN-REPORTBACK-PERSON-ATTRIBUTION-1129 option (c), owner-approved
# 11-29; ON THIS ROUTER — no new router, no new manifest row, no new table).
#
# A manager stack's own service must report back HOURS after the person's 120 s
# OBO window lapsed (and the 900 s refresh chain cannot cover "hours of work").
# Option (c) adds NO credential for that second hop: the manager sends back the
# ORIGIN RUN ID (W1, owner D-1 = A — no opaque MOD job id) and MOD RE-DERIVES
# the person, the stack and the tenant from rows only the OBO run route above
# can write, refusing anything it cannot prove:
#
#   the stack identity bearer (same two-factor shape as the run route, minus
#     the OBO token — the second hop needs no delegation credential at all, so
#     it works whether or not the refresh route lands; design section 5);
#   when an App key made the call instead, services/app_key_scope.py's
#     ``app-stack`` kind covers it (design OQ-3 = A: the App path is allowed,
#     stamped identically, and the audit names BOTH principals);
#   the handle is PROVEN, never trusted: the run row must exist IN THE STACK'S
#     TENANT (foreign run id -> 404, the same no-oracle rule as the run route),
#     carry ``initiated_by_stack_id`` = the path stack (stamped ONLY by the
#     OBO run route under a verified token), and have a ``stack_obo_token_uses``
#     row pointing at it (the jti burn proves the stack really performed that
#     OBO run-start). Anything missing -> 403 ``origin_run_not_proven``;
#   the person is the W1 run's ``triggered_by_user_id`` and must still be a
#     live ACTIVE user in the stack's tenant (a disabled person refuses);
#   the workflow must be in the stack's ``on_behalf_of.allowed_workflow_ids``
#     re-read from the DB AND (when an App is bound) in the App's
#     ``allowed_workflow_ids`` — the second-hop allow-list row (OQ-3);
#   BOUNDED (owner OQ-4 = A): ONE report-back per (origin_run_id, workflow_id)
#     via one atomic UPDATE ... WHERE on the existing jti-burn table
#     (``report_back_uses < 1``), the same shape as the git broker's bounded
#     contract replays — a replayed handle starts nothing;
#   the new authority: ``report_back_origin_run_id`` + ``report_back_person_user_id``
#     on the NEW run, written ONLY here, from the derived record. ``triggered_by_user_id``
#     on the report-back run STAYS the acting service user (owner OQ-5 = A:
#     authority = who acted) — the person is never laundered into it;
#   the read grant, per job: ONE ``ResourcePermission`` "view" row on the
#     report-back workflow, granter = the DERIVED PERSON (who holds "share" on
#     their own workflow through derived ownership), grantee = the ACTING
#     service user, expiry = ``stacks.report_back.grant_ttl_seconds`` (default
#     86400 s, admin-tunable). Not blanket: one row per (job, workflow) and
#     ``workflow_view_scope`` is per-workflow-id, so the service user still
#     sees nothing else;
#   audit event ``report_back_run_start`` (person_user_id, stack_id, origin_run_id,
#     report_run_id, workflow_id, app_id, jti, result) and the START IS FAIL-CLOSED:
#     when the audit row cannot be written the run is refused (same rule as the
#     run route's Q-4 = A). NO token text is ever logged — ids and jtis only.
# ---------------------------------------------------------------------------


class StackOboReportBackRequest(BaseModel):
    """POST body. ``origin_run_id`` is the ONLY handle (owner D-1 = A).

    ``extra="forbid"`` is the point: there is deliberately NO
    ``report_back_person_user_id`` field, so a caller-supplied person is a 422
    — the person is re-derived from durable rows, never taken from the body.
    """
    model_config = ConfigDict(extra="forbid")
    origin_run_id: int
    workflow_version_id: Optional[int] = None
    workflow_id: Optional[int] = None
    parameters: Optional[dict] = None
    cog_ids: Optional[list[int]] = []
    parent_folder_id: Optional[int] = None
    idempotency_key: str = Field(min_length=1, max_length=255)
    service: str = Field(min_length=1, max_length=64)


class StackOboReportBackOut(BaseModel):
    workflow_run_id: Optional[int] = None
    origin_run_id: Optional[int] = None
    person_user_id: Optional[int] = None
    stack_id: Optional[int] = None
    acting_user_id: Optional[int] = None
    workflow_id: Optional[int] = None
    idempotent_replay: bool = False
    grant_expires_at: Optional[str] = None


def _require_stack_obo_credentials_report_back(
        request: Request,
        authorization: Optional[str] = Header(None),
        db: Session = Depends(get_db),
):
    """The second hop's credential: the stack identity bearer ONLY.

    Same identity/tenant/opt-in rules as the run route's dependency (the ONLY
    difference is that this hop needs NO OBO token — the delegation expired
    hours ago, which is the whole point of the report-back). The App-key path
    is covered by ``require_bearer_or_api_key`` + the App's own scope, so the
    route carries BOTH dependencies and each one returns a context dict
    instead of raising, letting the ``finally`` audit every outcome.
    """
    ctx = {"denial": None, "stack": None, "ident": None}
    token_a = (authorization or "")[7:].strip() \
        if (authorization or "").lower().startswith("bearer ") else ""
    if not token_a:
        # The App-key second hop (design OQ-3 = A): no stack identity bearer,
        # the App's own key authenticated the call through
        # ``require_bearer_or_api_key`` (whose scope check already pinned the
        # path stack to the App). The route resolves the stack from the APP
        # below and refuses anything not bound.
        return ctx
    ident = verify_stack_identity_token(token_a, db=db) if token_a else None
    if ident is None:
        ctx["denial"] = "identity_token_invalid"
        return ctx
    # r5-lock-ok: dedicated report-back credential dependency
    stack = (db.query(models.PersistentStack)
             .filter(models.PersistentStack.id == _path_stack_id(request),
                     models.PersistentStack.tenant_id == ident.get("tenant_id"))
             .first())
    if stack is None or getattr(stack, "status", None) == "torn_down":
        ctx["denial"] = "stack_not_found"
        return ctx
    ctx["stack"] = stack
    if int(ident.get("stack_id", -1)) != int(stack.id):
        ctx["denial"] = "identity_wrong_stack"
        return ctx
    if not _obo_enabled_setting(db) or \
            (_stack_obo_config(db, stack) or {}).get("enabled") is not True:
        ctx["denial"] = "obo_not_enabled"
        return ctx
    ctx["ident"] = ident
    return ctx


def _report_back_grant_ttl_seconds(db: Session) -> int:
    """``stacks.report_back.grant_ttl_seconds`` (default 86400 s, owner D-2).

    A non-int / non-positive read falls back to the default, never to
    unlimited — the grant is bounded in every path."""
    try:
        v = int(_platform_settings.get_setting(
            "stacks.report_back.grant_ttl_seconds", db=db))
    except Exception:  # noqa: BLE001 — default, never unlimited
        return REPORT_BACK_GRANT_DEFAULT_TTL_SECONDS
    if v <= 0:
        return REPORT_BACK_GRANT_DEFAULT_TTL_SECONDS
    return v


def _derive_report_back_record(db, *, stack, origin_run_id: int):
    """The PROOF leg (design 4 step 2): person/stack/tenant re-derived from
    rows MOD already wrote, never from the body.

    Returns ``(origin_run_row, person_user_id, denial_reason)``; a non-None
    reason means nothing was provable. Three legs must all hold:
      (1) the run row exists IN THE STACK'S TENANT (tenant-pinned query: a
          foreign tenant's run id resolves to None -> 404, never an oracle);
      (2) ``initiated_by_stack_id`` equals the PATH stack — that column is
          stamped ONLY by the OBO run route above under a verified token, so
          a run the stack never started through the delegation cannot be
          used as a handle (an unknown or forged run id fails here);
      (3) a ``stack_obo_token_uses`` row with ``workflow_run_id`` = the handle
          and ``stack_id`` = the path stack exists — the jti burn proves the
          stack really performed that OBO run-start.
    The person is then the W1 run's ``triggered_by_user_id`` and must still be
    a live ACTIVE user in the stack's tenant (a disabled or soft-deleted
    person refuses; the soft-delete tombstone is invisible to this query).
    """
    # r5-lock-ok: origin run lookup tenant-pinned to the stack's tenant (leg 1)
    origin = (db.query(models.WorkflowRun)
              .filter(models.WorkflowRun.id == int(origin_run_id),
                      models.WorkflowRun.tenant_id == int(stack.tenant_id))
              .first())
    if origin is None:
        return None, None, "origin_run_not_found"
    if origin.initiated_by_stack_id is None or \
            int(origin.initiated_by_stack_id) != int(stack.id):
        return None, None, "origin_run_not_started_by_stack"
    # r5-lock-ok: stack_obo_token_uses row scoped to the path stack (leg 3 jti burn)
    use = (db.query(models.StackOboTokenUse)
           .filter(models.StackOboTokenUse.stack_id == int(stack.id),
                   models.StackOboTokenUse.workflow_run_id == int(origin_run_id))
           .first())
    if use is None:
        return None, None, "origin_run_use_row_missing"
    person_id = origin.triggered_by_user_id
    if person_id is None:
        return None, None, "origin_run_person_missing"
    # r5-lock-ok: person lookup tenant-pinned to the stack's tenant
    person = (db.query(models.User)
              .filter(models.User.id == int(person_id),
                      models.User.tenant_id == int(stack.tenant_id))
              .first())
    if person is None or person.status != models.UserStatus.ACTIVE:
        return None, None, "origin_run_person_not_active"
    return origin, int(person_id), None


def _claim_report_back_use(db, *, stack_id: int, origin_run_id: int) -> bool:
    """ONE report-back per (origin run, workflow) — the owner's bounded rule
    (OQ-4 = A), reusing the ``stack_obo_token_uses`` row as the counter.

    Insert-if-absent (a unique-violation race is fine: the loser finds the
    winner's row) then ONE atomic UPDATE whose WHERE carries the limit
    (``report_back_uses < 1``); True iff rowcount == 1, so two concurrent
    spenders can never both pass. Same shape as the git broker's bounded
    contract replays on ``stack_git_token_uses``."""
    col = models.StackOboTokenUse.report_back_uses
    stmt = (sa_update(models.StackOboTokenUse)
            .where(models.StackOboTokenUse.stack_id == int(stack_id),
                   models.StackOboTokenUse.workflow_run_id == int(origin_run_id),
                   col < 1)
            .values(**{"report_back_uses": col + 1}))
    try:
        res = db.execute(stmt)
        db.commit()
    except IntegrityError:
        db.rollback()
        return False
    return getattr(res, "rowcount", 0) == 1


def _release_report_back_use(db, *, stack_id: int, origin_run_id: int) -> bool:
    """Give back the ONE report-back claim after a failure that left NO run
    (FIX-REPORTBACK-CLAIM-AND-GRANT-1130 [V:1.1.2]): the claim and the run start
    are one unit, so the origin can retry. Atomic ``report_back_uses - 1``
    guarded by ``> 0`` (never negative). Best effort; False when it could not
    be written (the claim then stays spent, the old behaviour)."""
    col = models.StackOboTokenUse.report_back_uses
    try:
        db.rollback()
        db.execute(sa_update(models.StackOboTokenUse)
                   .where(models.StackOboTokenUse.stack_id == int(stack_id),
                          models.StackOboTokenUse.workflow_run_id == int(origin_run_id),
                          col > 0)
                   .values(**{"report_back_uses": col - 1}))
        db.commit()
        return True
    except Exception:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False


def _grant_report_back_view(db, *, tenant_id: int, person_user_id: int,
                            grantee_user_id: int, workflow_id: int,
                            ttl_seconds: int):
    """ONE "view" grant on the report-back workflow (design 4 step 4).

    Granter = the DERIVED PERSON (who holds "share" on their own workflow
    through derived ownership, ``resource_permissions.py`` semantics), grantee
    = the ACTING service user, expiry = now + the TTL setting. Returns the
    grant's ``expires_at`` or None when it could not be written — the route
    then refuses (fail closed: a run nobody can read back is worse than no
    run). Never a wildcard row, so the service user gains exactly this one
    workflow id and nothing else.
    """
    from resource_permissions import authorize, grant_resource_permission
    # V112: the person lookup is TENANT-PINNED to the grant's tenant. A user of
    # another tenant is never found here, so the grant path treats a cross-tenant
    # person exactly like 'person not found' (returns None; the route then refuses
    # fail-closed) — never a grant attributed to a granter in another tenant.
    # r5-lock-ok: person lookup tenant-pinned to the grant's tenant (V112 fix)
    person = (db.query(models.User)
              .filter(models.User.id == int(person_user_id),
                      models.User.tenant_id == int(tenant_id))
              .first())
    if person is None:
        return None
    if not authorize(db, person, models.ResourceType.WORKFLOW, "share",
                     int(workflow_id)):
        return None
    perm = grant_resource_permission(
        db, tenant_id=int(tenant_id), user_id=int(grantee_user_id),
        resource_type=models.ResourceType.WORKFLOW, capability_name="view",
        resource_id=int(workflow_id),
        granted_by_user_id=int(person_user_id))
    if perm is None:
        return None
    perm.expires_at = datetime.now(timezone.utc) + timedelta(
        seconds=int(ttl_seconds))
    db.commit()
    return perm.expires_at


def _audit_report_back(db, *, tenant_id, person_user_id, stack_id, origin_run_id,
                       report_run_id, workflow_id, app_id, jti,
                       result) -> bool:
    """The report-back audit row (event ``report_back_run_start``, the fields
    the owner asked for). Returns False when the write FAILED — the route then
    refuses (fail CLOSED, same rule as the run route's Q-4 = A).

    ``person_user_id`` names the person on whose behalf the service acted,
    ``app_id`` names the App that acted when an App key made the call (the
    audit's ``_with_request_app_id`` already folds that in; it is passed
    explicitly here so the row names BOTH principals), ``jti`` is the ORIGIN
    token's jti from the burn row. NO token text, ever."""
    try:
        db.add(models.AuditEvent(
            tenant_id=tenant_id, user_id=person_user_id,
            event_name="report_back_run_start",
            details={
                "person_user_id": person_user_id,
                "stack_id": stack_id,
                "origin_run_id": origin_run_id,
                "report_run_id": report_run_id,
                "workflow_id": workflow_id,
                "app_id": app_id,
                "jti": jti,
                "result": result,
                "remote_ip_class": "stack",
            },
        ))
        db.commit()
        return True
    except Exception:  # noqa: BLE001 — the caller decides (fail closed here)
        db.rollback()
        return False


@router.post("/{stack_id}/on-behalf-of/report-back/runs",
             summary="Start a report-back run attributed to the origin run's person",
             status_code=202, response_model=StackOboReportBackOut)
async def stack_obo_report_back(
        stack_id: int,
        request: Request,
        body: StackOboReportBackRequest,
        db: Session = Depends(get_db),
        creds: dict = Depends(_require_stack_obo_credentials_report_back),
        principal: models.User = Depends(require_bearer_or_api_key),
):
    """Start the report-back run W2 for a bound App / the stack's own service.

    Order (design 4): the credentials (stack identity bearer, or an App key
    inside the App's scope) -> body size -> the handle PROVEN from durable
    rows (404 foreign tenant, 403 ``origin_run_not_proven`` otherwise) -> the
    person still ACTIVE -> tenant-scoped version lookup -> the allow-lists
    (the stack's ``on_behalf_of.allowed_workflow_ids`` AND, when an App is
    bound, the App's ``allowed_workflow_ids``) -> the BOUNDED claim (one per
    (origin run, workflow)) -> the acting service user ->
    ``trigger_workflow_run`` -> stamp ``report_back_origin_run_id`` /
    ``report_back_person_user_id`` on the new run -> the per-job "view" grant
    -> audit; a failed audit write REFUSES the start (fail closed).
    ``triggered_by_user_id`` on the new run stays the acting service user.
    """
    result = {"outcome": "error:500", "run_id": None, "replay": False,
              "workflow_id": None, "version_id": None, "person_user_id": None,
              "acting_user_id": None, "grant_expires_at": None,
              "origin_run_id": None}
    origin_jti_of = [None]
    stack_of: list = [None]
    rb_bg: list = [None]
    # claim bookkeeping: claimed = this call spent the bounded use; started =
    # trigger_workflow_run returned a run (never released once a run exists).
    claim_state = {"claimed": False, "started": False, "origin": None}

    async def _work() -> dict:

        def deny(reason: str, status: int, detail: Optional[str] = None):
            result["outcome"] = f"denied:{reason}"
            raise HTTPException(status_code=status,
                                detail=detail or GENERIC_401)

        if creds["denial"]:
            reason = creds["denial"]
            if reason == "stack_not_found":
                deny("stack_not_found", 404, "Persistent stack not found")
            if reason == "obo_not_enabled":
                deny("obo_not_enabled", 403, "on-behalf-of is not enabled")
            if reason == "identity_wrong_stack":
                deny("identity_wrong_stack", 403, GENERIC_401)
            deny("bad_credentials", 401, GENERIC_401)

        stack = creds["stack"]
        key_row = None
        if stack is None:
            # App-key hop: the stack is the App's bound target, and it must
            # equal the path id (never the body).
            # The App-key hop: the funnel records the key that authenticated
            # on request.state (contextvar writes in that sync dependency do
            # not reach an async route), so the App is resolved from the KEY
            # ROW, never from a header or the body.
            caller_key_id = getattr(request.state, "auth_api_key_id", None)
            # r5-lock-ok: caller's own API key row (authenticated key id on request.state)
            key_row = (db.query(models.ApiKey)
                       .filter(models.ApiKey.id == caller_key_id,
                               models.ApiKey.deleted_at.is_(None)).first()) \
                if caller_key_id is not None else None
            caller_app_id = getattr(key_row, "app_id", None)
            if caller_app_id is None:
                deny("no_app_key", 401, GENERIC_401)
            # r5-lock-ok: App bound to the caller's own authenticated key row
            app_row = (db.query(models.App)
                       .filter(models.App.id == int(caller_app_id),
                               models.App.deleted_at.is_(None)).first())
            if (app_row is None or app_row.status != "active"
                    or app_row.target_kind != "stack-service"
                    or app_row.stack_id is None
                    or int(app_row.stack_id) != int(stack_id)):
                deny("app_not_bound", 404, "Persistent stack not found")
            # r5-lock-ok: stack lookup tenant-pinned to the App's tenant
            stack = (db.query(models.PersistentStack)
                     .filter(models.PersistentStack.id == int(stack_id),
                             models.PersistentStack.tenant_id
                             == int(app_row.tenant_id)).first())
            if stack is None or getattr(stack, "status", None) == "torn_down":
                deny("stack_not_found", 404, "Persistent stack not found")
            if not _obo_enabled_setting(db) or \
                    (_stack_obo_config(db, stack) or {}).get("enabled") is not True:
                deny("obo_not_enabled", 403, "on-behalf-of is not enabled")
        stack_of[0] = stack

        # body size cap (413) — same rule as the run route
        raw = json.dumps(body.parameters, default=str) \
            if body.parameters is not None else ""
        if len(raw.encode()) > _max_body_bytes():
            deny("body_too_large", 413, "Request body too large")

        if not (body.workflow_version_id or body.workflow_id):
            deny("missing_workflow_ref", 422,
                 "workflow_version_id or workflow_id is required")

        # the acting principal (the App's service user / the stack's own)
        if principal is None:
            deny("principal_missing", 401, GENERIC_401)
        if int(principal.tenant_id) != int(stack.tenant_id):
            deny("principal_foreign_tenant", 404, "Persistent stack not found")

        # the handle, PROVEN (never trusted)
        origin_run_id = int(body.origin_run_id)
        result["origin_run_id"] = origin_run_id
        origin, person_user_id, why = _derive_report_back_record(
            db, stack=stack, origin_run_id=origin_run_id)
        if why == "origin_run_not_found":
            deny("origin_run_not_found", 404, "Origin run not found")
        if why is not None:
            deny("origin_run_not_proven", 403, "origin_run_not_proven")
        result["person_user_id"] = person_user_id

        # the origin run's own jti (the burn row) — the audit names it
        # r5-lock-ok: stack_obo_token_uses row scoped to the path stack (origin jti audit)
        use_row = (db.query(models.StackOboTokenUse)
                   .filter(models.StackOboTokenUse.stack_id == int(stack.id),
                           models.StackOboTokenUse.workflow_run_id
                           == origin_run_id)
                   .first())
        origin_jti_of[0] = str(use_row.jti)[:64] if use_row is not None else None

        # tenant-scoped version lookup (the STACK's tenant from the DB row)
        version_id = body.workflow_version_id
        if version_id is None:
            wf0 = get_workflow_by_id(db, workflow_id=body.workflow_id,
                                     tenant_id=stack.tenant_id)
            if wf0 is None:
                deny("workflow_not_found", 404, "Workflow version not found")
            version_id = wf0.latest_version_id
        db_version = get_workflow_version_by_id(
            db, version_id=version_id, tenant_id=stack.tenant_id)
        if db_version is None:
            deny("workflow_not_found", 404, "Workflow version not found")
        parent_workflow = get_workflow_by_id(
            db, workflow_id=db_version.workflow_id, tenant_id=stack.tenant_id)
        if parent_workflow is None:
            deny("workflow_not_found", 404, "Workflow version not found")
        result["workflow_id"] = int(db_version.workflow_id)
        result["version_id"] = int(version_id)

        # the allow-lists, re-read from the DB (the stack's opt-in AND, when an
        # App is bound, the App's own allowed_workflow_ids — design OQ-3)
        obo_cfg = _stack_obo_config(db, stack) or {}
        allowed = obo_cfg.get("allowed_workflow_ids")
        if not isinstance(allowed, list) or \
                int(db_version.workflow_id) not in [int(a) for a in allowed]:
            deny("workflow_not_allowed", 403, "workflow_not_allowed")
        # the second-hop App allow-list (design OQ-3 = A): the App's own
        # allowed_workflow_ids must cover the report-back workflow too, on
        # top of the stack's on_behalf_of list. The credential scope itself
        # (services/app_key_scope.py + services/stack_identity.py, the new
        # ``app-stack-path`` kind) already pinned the path stack to the App.
        from services.stack_identity import _active_targeting_app
        bound_app = _active_targeting_app(db, stack)
        if bound_app is not None:
            app_allowed = bound_app.allowed_workflow_ids
            if not isinstance(app_allowed, list) or \
                    int(db_version.workflow_id) not in [int(a) for a in app_allowed]:
                deny("app_workflow_not_allowed", 403,
                     "workflow_not_allowed_for_app")

        # BOUNDED: one report-back per (origin run, workflow)
        if not _claim_report_back_use(
                db, stack_id=int(stack.id), origin_run_id=origin_run_id):
            deny("report_back_already_used", 409,
                 "This origin run already has a report-back for this workflow.")
        claim_state["claimed"] = True
        claim_state["origin"] = origin_run_id

        # the acting authority: the resolved SERVICE user (the App's service
        # account). A person Bearer is refused here — this hop has no person
        # credential at all by design, and the person is stamped from the
        # PROVEN origin run, never taken from the caller.
        svc_user = principal
        if svc_user is None or not getattr(svc_user, "is_service_account", False) \
                or svc_user.status != models.UserStatus.ACTIVE:
            deny("principal_not_service_user", 403, "principal_not_service_user")
        result["acting_user_id"] = int(svc_user.id)

        # FIX-REPORTBACK-ACTIVE-RUN-REUSE-1130 [V:1.1.2]: trigger_workflow_run
        # answers an ACTIVE run of this version by the same acting user with
        # THAT run (duplicate=True) instead of creating one. Stamping or
        # granting for it would hand person B a view on person A's run and
        # overwrite A's stamp. Refuse BEFORE the grant is written; the claim
        # is released by the BaseException path (claimed, not started).
        from crud import workflows_domains_workflows as _wf_crud
        _purpose = "production"  # the run_request below never sets purpose
        if _wf_crud.get_active_run_for_dedup(
                db, int(version_id), int(svc_user.id), _purpose) is not None:
            deny("report_back_run_already_active", 409,
                 "report_back_run_already_active")

        # the per-job read grant BEFORE the start: fail-CLOSED means a run
        # nobody can read back is never created at all.
        ttl = _report_back_grant_ttl_seconds(db)
        expires = _grant_report_back_view(
            db, tenant_id=int(stack.tenant_id), person_user_id=person_user_id,
            grantee_user_id=int(svc_user.id),
            workflow_id=int(db_version.workflow_id), ttl_seconds=ttl)
        if expires is None:
            deny("grant_not_writable", 500,
                 "Report-back grant could not be written")

        run_request = schemas.WorkflowRunRequest(
            cog_ids=body.cog_ids or [],
            parent_folder_id=body.parent_folder_id,
            extra_variables=body.parameters or None,
            idempotency_key=body.idempotency_key,
        )
        # FIX-OBO-RUN-NEVER-STARTS applies to this hop too: the run route hands
        # its BackgroundTasks to trigger_workflow_run and attaches it to the
        # 202, so the report-back run actually starts (passing None makes the
        # enqueue leg raise and the whole call 502).
        from starlette.background import BackgroundTasks
        bg = BackgroundTasks()
        rb_bg[0] = bg
        # FIX-REPORTBACK-CLAIM-AND-GRANT-1130 [V:1.1.2]: hand the App run
        # context down (the same hand-down the app-key route twins make) so
        # ``_user_can_access_workflow`` applies the App branch. The verdict stays
        # BOUNDED: only view/execute, only workflows in the App's
        # allowed_workflow_ids (already enforced above), the key's own
        # read-only / capability_scope still honoured. No App bound -> no
        # context -> the per-user grant check applies exactly as before.
        from types import SimpleNamespace
        from utils.request_principal import (
            set_app_run_key, reset_app_run_key)
        run_ctx = key_row if key_row is not None else (
            SimpleNamespace(id=None, app_id=int(bound_app.id),
                            is_read_only=False, capability_scope=None)
            if bound_app is not None else None)
        _ak_token = set_app_run_key(run_ctx) if run_ctx is not None else None
        try:
            resp = trigger_workflow_run(
                version_id=int(version_id), run_request=run_request,
                background_tasks=bg, db=db, current_user=svc_user,
                idempotency_key_header=body.idempotency_key,
            )
        finally:
            if _ak_token is not None:
                reset_app_run_key(_ak_token)
        if isinstance(resp, dict) and resp.get("duplicate"):
            # race window past the pre-check: the helper reused an existing
            # active run. Not ours: no stamp, claim released, refuse.
            deny("report_back_run_already_active", 409,
                 "report_back_run_already_active")
        if isinstance(resp, dict) and resp.get("workflow_run_id"):
            run_id = int(resp["workflow_run_id"])
        elif isinstance(resp, dict) and resp.get("id"):
            run_id = int(resp["id"])
        else:
            run_id = None
        result["run_id"] = run_id
        result["outcome"] = "started"
        claim_state["started"] = run_id is not None

        # stamp the new authority on the run the run route just created —
        # ONLY here, ONLY from the derived record, never from the body.
        # r5-lock-ok: report-back stamping on the fresh run (owned by this route)
        run_row = (db.query(models.WorkflowRun)
                   .filter(models.WorkflowRun.id == run_id).first()) \
            if run_id is not None else None
        if run_row is not None:
            run_row.report_back_origin_run_id = origin_run_id
            run_row.report_back_person_user_id = person_user_id
            db.commit()

        result["grant_expires_at"] = expires.isoformat()

        return {
            "workflow_run_id": run_id,
            "origin_run_id": origin_run_id,
            "person_user_id": person_user_id,
            "stack_id": int(stack.id),
            "acting_user_id": int(svc_user.id),
            "workflow_id": int(db_version.workflow_id),
            "idempotent_replay": False,
            "grant_expires_at": expires.isoformat(),
        }

    outcome = "error:500"
    app_id = None
    _key_id = getattr(request.state, "auth_api_key_id", None)
    if _key_id is not None:
        # r5-lock-ok: caller's own API key row (authenticated key id on request.state)
        _krow = (db.query(models.ApiKey)
                 .filter(models.ApiKey.id == _key_id).first())
        app_id = getattr(_krow, "app_id", None) if _krow is not None else None
    try:
        try:
            try:
                payload = await _work()
            except BaseException:
                # the claim and the run start are ONE unit: a failure with no
                # run started gives the claim back so the origin can retry.
                if claim_state["claimed"] and not claim_state["started"]:
                    _release_report_back_use(
                        db, stack_id=int(stack_of[0].id if stack_of[0]
                                         else stack_id),
                        origin_run_id=int(claim_state["origin"]))
                raise
        except HTTPException as exc:
            if result["outcome"].startswith("denied:"):
                outcome = f"denied:{result['outcome'].split(':', 1)[1]}"
            else:
                outcome = f"error:{exc.status_code}"
            audited = _audit_report_back(
                db, tenant_id=(stack_of[0].tenant_id if stack_of[0] else None),
                person_user_id=result["person_user_id"],
                stack_id=(stack_of[0].id if stack_of[0] else stack_id),
                origin_run_id=result["origin_run_id"], report_run_id=None,
                workflow_id=result["workflow_id"], app_id=app_id, jti=None,
                result=outcome)
            if not audited:
                raise HTTPException(
                    status_code=500,
                    detail="Report-back call refused: audit could not be "
                           "written (fail closed)")
            raise
    finally:
        if result["outcome"] == "started":
            outcome = result["outcome"]
            ok = _audit_report_back(
                db, tenant_id=stack_of[0].tenant_id if stack_of[0] else None,
                person_user_id=result["person_user_id"],
                stack_id=(stack_of[0].id if stack_of[0] else stack_id),
                origin_run_id=result["origin_run_id"],
                report_run_id=result["run_id"],
                workflow_id=result["workflow_id"], app_id=app_id,
                jti=origin_jti_of[0], result=outcome)
            if not ok:
                raise HTTPException(
                    status_code=500,
                    detail="Report-back call refused: audit could not be "
                           "written (fail closed)")
        elif outcome == "error:500":
            _audit_report_back(
                db, tenant_id=stack_of[0].tenant_id if stack_of[0] else None,
                person_user_id=result["person_user_id"],
                stack_id=(stack_of[0].id if stack_of[0] else stack_id),
                origin_run_id=result["origin_run_id"], report_run_id=None,
                workflow_id=result["workflow_id"], app_id=app_id, jti=None,
                result="error:500")
    return JSONResponse(status_code=202, content=payload,
                        background=rb_bg[0])



# ---------------------------------------------------------------------------
# V112-READ-OWN-RUN-RESULT-1130 — GET /v1/stacks/{stack_id}/on-behalf-of/runs/
# {run_id}/result ON THIS ROUTER (no new router, no new manifest row).
# A stack holding ONLY its identity token (mod-stack-identity-v1; the 120 s
# OBO token is long expired when a run finishes) reads the result of a run IT
# started via the OBO run route above, and nothing else. Ownership is proven
# from the DB on every call: the run is in the stack's tenant, carries
# initiated_by_stack_id == this stack, AND a stack_obo_token_uses row links
# (this stack, this run). Any miss is the SAME 404 (no existence oracle). The
# person is WorkflowRun.triggered_by_user_id: the result is assembled for THAT
# user, so the existing per-workflow view gate applies to the person and the
# delegation never exceeds the person's own rights. Read-only, additive.
# ---------------------------------------------------------------------------
def _require_stack_obo_read_identity(
        request: Request,
        authorization: Optional[str] = Header(None),
        db: Session = Depends(get_db),
):
    """Dedicated identity-only credential check for the own-run result read
    (never a shared funnel). Returns a ctx dict with a ``denial`` string
    instead of raising so the route audits EVERY outcome, 401 included;
    ``verify_stack_identity_token`` is the real credential check (signature,
    typ, expiry). The stack row is resolved in the VERIFIED token's tenant."""
    ctx = {"denial": None, "stack": None}
    token_a = (authorization or "")[7:].strip() \
        if (authorization or "").lower().startswith("bearer ") else ""
    ident = verify_stack_identity_token(token_a, db=db) if token_a else None
    if ident is None:
        ctx["denial"] = "identity_token_invalid"
        return ctx
    # r5-lock-ok: dedicated credential dependency, tenant-pinned stack lookup
    stack = (db.query(models.PersistentStack)
             .filter(models.PersistentStack.id == _path_stack_id(request),
                     models.PersistentStack.tenant_id == ident.get("tenant_id"))
             .first())
    if stack is None or getattr(stack, "status", None) == "torn_down":
        ctx["denial"] = "stack_not_found"
        return ctx
    ctx["stack"] = stack
    if int(ident.get("stack_id", -1)) != int(stack.id):
        ctx["denial"] = "identity_wrong_stack"
    return ctx


def _result_read_rate_ok(db: Session, stack_id: int) -> bool:
    try:
        cap = int(_platform_settings.get_setting(
            "stacks.obo.result_read_per_min_per_stack", db=db))
    except Exception:  # noqa: BLE001 — generous default keeps the breaker open
        cap = 600
    now = time.monotonic()
    key = ("result", stack_id)
    with _BUCKET_LOCK:
        dq = _BUCKET.setdefault(key, [])
        while dq and now - dq[0] > 60.0:
            dq.pop(0)
        if len(dq) >= cap:
            return False
        dq.append(now)
    return True


def _audit_result_read(db: Session, *, stack, stack_id: int,
                       run_id: int, acting_user_id: Optional[int],
                       result: str) -> None:
    """Best-effort audit row (a read of an EXISTING result must not 500 on an
    audit hiccup; the run START already failed closed)."""
    try:
        db.add(models.AuditEvent(
            tenant_id=(stack.tenant_id if stack else None),
            user_id=acting_user_id, event_name="stack_obo_result_read",
            details={"stack_id": stack_id, "run_id": run_id,
                     "acting_user_id": acting_user_id, "result": result,
                     "remote_ip_class": "stack"}))
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()


@router.get("/{stack_id}/on-behalf-of/runs/{run_id}/result",
            summary="Read the result of a run this stack started (OBO)",
            response_model=Dict[str, Any])
def stack_obo_run_result(
        stack_id: int,
        run_id: int,
        request: Request,
        db: Session = Depends(get_db),
        creds: dict = Depends(_require_stack_obo_read_identity),
):
    """Own-run result read: see the block comment above. 401 bad identity,
    403 identity of another stack, 404 unknown stack / not this stack's run /
    person can no longer view / read window closed, 429 rate limited."""
    from datetime import datetime, timezone
    from services._base import NotFoundError
    from services import run_result_service
    from utils.minio_client import MinioClient

    stack = creds["stack"]
    outcome, user_id = "error:500", None
    try:
        denial = creds["denial"]
        if denial == "stack_not_found":
            outcome = "denied:stack_not_found"
            raise HTTPException(404, "Persistent stack not found")
        if denial == "identity_wrong_stack":
            outcome = "denied:identity_wrong_stack"
            raise HTTPException(403, GENERIC_401)
        if denial:
            outcome = "denied:bad_credentials"
            raise HTTPException(401, GENERIC_401)

        def _miss(reason: str):
            nonlocal outcome
            outcome = f"denied:{reason}"
            raise HTTPException(404, "Run not found")

        if not _result_read_rate_ok(db, int(stack.id)):
            outcome = "denied:rate_limited"
            raise HTTPException(429, "Too many result reads")
        # r5-lock-ok: ownership proof of a run by (tenant, initiating stack)
        run = (db.query(models.WorkflowRun)
               .filter(models.WorkflowRun.id == run_id,
                       models.WorkflowRun.tenant_id == stack.tenant_id,
                       models.WorkflowRun.initiated_by_stack_id == stack.id)
               .first())
        if run is None:
            _miss("run_not_owned")
        # r5-lock-ok: the jti-burn link row owned by this router
        link = (db.query(models.StackOboTokenUse)
                .filter(models.StackOboTokenUse.stack_id == stack.id,
                        models.StackOboTokenUse.workflow_run_id == run_id)
                .order_by(models.StackOboTokenUse.id.asc()).first())
        if link is None:
            _miss("run_link_missing")
        try:
            window = int(_platform_settings.get_setting(
                "stacks.obo.result_read_window_seconds", db=db))
        except Exception:  # noqa: BLE001
            window = 86400
        if window > 0 and link.created_at is not None:
            started = link.created_at
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - started).total_seconds() > window:
                _miss("window_closed")
        user_id = run.triggered_by_user_id
        # r5-lock-ok: the person the OBO route ran the trigger as
        person = (db.query(models.User)
                  .filter(models.User.id == user_id,
                          models.User.tenant_id == stack.tenant_id)
                  .first()) if user_id else None
        if person is None:
            _miss("person_missing")
        try:
            payload = run_result_service.get_run_result(
                db, run_id=run_id, tenant_id=int(stack.tenant_id),
                user=person, minio_client=MinioClient(
                    tenant_id=int(stack.tenant_id)))
        except NotFoundError:
            _miss("person_cannot_view")
        outcome = "read"
        return payload
    finally:
        _audit_result_read(db, stack=stack, stack_id=stack_id, run_id=run_id,
                           acting_user_id=user_id, result=outcome)
