"""BUILD-OBO-MINT-IN-STACK-CALL-1129 — the OBO delegation mint for ONE stack call.

Design: results-1110/DESIGN-STACK-CALL-OBO-MINT-1129.md sections 1,2,3,5,6
(owner chose to BUILD before 12-01, token option c). `routers/stack_call.py`
stays a thin proxy; the mint + audit rules live HERE so the route keeps its
import list short and the module imports standalone in a fresh process.

Rule (design 2): the mint NEVER raises. A refused mint (sub_kind outside
{user, api_key}, a stack that did not opt in, no signing key, a DB hiccup)
returns None -> no `X-MOD-On-Behalf-Of` header -> the stack call proceeds
exactly as today. The OBO run route (`POST /v1/stacks/{id}/on-behalf-of/runs`)
is the only place the token has power, so losing it must never break the call.

Audit posture (design 3): one `AuditEvent(event_name="stack_obo_mint")` row per
mint ATTEMPT that gets past the opt-in check (allowed AND refused), fields
stack_id, service, sub, sub_kind, jti, call_ref, tenant_id, ttl_seconds,
result, deny_reason — NEVER the token. The write is FAIL-OPEN here, the same
posture as `stack_call._audit`: the call is the product, so a DB hiccup must
not 500 every opted-in stack's calls. Contrast the git-broker mint and the OBO
USE, which are fail-CLOSED (no token without a row) — that asymmetry is
asserted in tests, not smuggled into a cap.
"""
from __future__ import annotations

import base64
import json
from typing import Any, Dict, Optional

import models
from services import platform_settings as _platform_settings
from utils.build_task_token import (mint_stack_obo_token,
                                    STACK_OBO_TOKEN_MAX_TTL_SECONDS,
                                    OBO_TOKEN_TYPE)

from product_names import themed_logger

logger = themed_logger(__name__, 'stacks')

OBO_MINT_EVENT = "stack_obo_mint"
OBO_MINTABLE_SUB_KINDS = ("user", "api_key")  # never "service": no chains


def obo_enabled(db) -> bool:
    """Platform switch ``stacks.obo_enabled`` (default True; 2b-9).

    Same key ``routers/stack_obo.py`` reads, so the mint and the run route can
    never disagree about whether the feature is on. A settings read failure
    degrades to ON (never breaks the call)."""
    try:
        return bool(_platform_settings.get_setting("stacks.obo_enabled", db=db))
    except Exception:  # noqa: BLE001
        return True


def stack_obo_config(stack) -> Optional[dict]:
    """The stack's TOP-LEVEL ``on_behalf_of`` map (design 5: top-level is the
    real shape — ``identity_tenancy.py`` writes it as a sibling of
    ``identity_claim``/``git_broker``; the per-service wording in the
    ``build_task_token.py`` banner was stale prose)."""
    cfg = getattr(stack, "caller_identity_config", None)
    if not isinstance(cfg, dict):
        return None
    obo = cfg.get("on_behalf_of")
    return obo if isinstance(obo, dict) else None


def mint_for_call(*, db, caller, stack, sub: str, sub_kind: str, service: str,
                  method: str, path: str, body: bytes,
                  ttl_seconds: int = STACK_OBO_TOKEN_MAX_TTL_SECONDS,
                  key_id: Optional[int] = None):
    """Mint the OBO token for ONE stack call, or None. NEVER raises.

    Returns ``(token_or_None, claims)`` where ``claims`` is what the audit row
    carries (never the token). ``sub_kind``/``sub`` come from
    ``routers.stack_call._caller_claims`` — the auth dependency's RESULT, never
    a re-read header — so a stack_identity (service) caller or an unknown
    channel is refused here with an explicit deny_reason, before the mint.

    FIX-OBO-MINT-REVIEW-1129: ``key_id`` (F-1) is the caller's API-key row id
    from the same ``_caller_claims`` result; it is threaded to the mint so an
    api-key delegation carries the claim the use-time expiry re-check needs.
    F-5: every line that can touch a DB-backed value (``stack.tenant_id``,
    the token read-back, the caller-claims computation in the caller) now sits
    inside a try, so the "NEVER raises" contract has no unguarded lines left.
    """
    try:
        obo_cfg = stack_obo_config(stack)
    except Exception:  # noqa: BLE001 — a row/config hiccup must not fail the call
        logger.warning("stack_obo_mint: config read failed — call proceeds "
                       "without the header stack=%s", int(stack.id))
        return None, {"sub": sub, "sub_kind": sub_kind, "result": "config_error"}
    try:  # F-5 (FIX-OBO-MINT-REVIEW-1129): the row read is inside the guard now
        tenant_id = int(stack.tenant_id)
    except Exception:  # noqa: BLE001 — same posture as the config read above
        logger.warning("stack_obo_mint: tenant read failed — call proceeds "
                       "without the header stack=%s", int(stack.id))
        return None, {"sub": sub, "sub_kind": sub_kind, "result": "tenant_error"}

    def _denied(reason: str, cfg=obo_cfg) -> tuple:
        _audit_mint(db, caller=caller, stack=stack, service=service, sub=sub,
                    sub_kind=sub_kind,
                    jti=None, call_ref=None, obo_cfg=cfg, result="denied",
                    deny_reason=reason, ttl_seconds=ttl_seconds,
                    key_id=key_id)
        return None, {"sub": sub, "sub_kind": sub_kind, "jti": None,
                      "call_ref": None, "result": "denied", "deny_reason": reason}

    if not obo_enabled(db):
        return _denied("obo_disabled_setting")
    if not _opt_in_ok(obo_cfg):
        # A stack that did not opt in is NOT audited (design OQ-5: zero noise,
        # and today's bytes stay byte-identical for every plain call).
        return None, {"sub": sub, "sub_kind": sub_kind, "result": "not_opted_in"}
    if sub_kind not in OBO_MINTABLE_SUB_KINDS:
        return _denied("sub_kind_not_allowed")

    try:
        token = mint_stack_obo_token(
            stack_id=int(stack.id), tenant_id=tenant_id, sub=sub,
            sub_kind=sub_kind, service=service, method=method, path=path,
            body=body, on_behalf_of=obo_cfg, ttl_seconds=ttl_seconds,
            key_id=key_id)
    except ValueError as exc:  # mint refused (sub_kind / opt-in re-check)
        return _denied(str(exc)[:120])
    except Exception as exc:  # no signing key / keyring hiccup
        logger.warning("stack_obo_mint: mint unavailable (%s) — call proceeds "
                       "without the header stack=%s", type(exc).__name__,
                       int(stack.id))
        return _denied("mint_error:" + type(exc).__name__)

    try:  # F-5: the read-back sits inside the never-raises guard too
        jti, call_ref = _token_facts(token)
    except Exception as exc:  # noqa: BLE001 — the read-back failed
        # N-3 (REVIEW-OBO-MINT-FIX-1129): the swallow logs the REASON
        # (exception type only — NEVER the token) so a broken read-back is
        # visible to auditors instead of silently nulling jti/call_ref.
        logger.warning(
            "stack_obo_mint: token read-back failed (%s) — mint row keeps "
            "null jti/call_ref (no token text logged)", type(exc).__name__)
        jti, call_ref = None, None
    _audit_mint(db, caller=caller, stack=stack, service=service, sub=sub,
                sub_kind=sub_kind,
                jti=jti, call_ref=call_ref, obo_cfg=obo_cfg, result="allowed",
                deny_reason=None, ttl_seconds=ttl_seconds, key_id=key_id)
    return token, {"sub": sub, "sub_kind": sub_kind, "jti": jti,
                   "call_ref": call_ref, "result": "allowed", "deny_reason": None}


def _opt_in_ok(on_behalf_of) -> bool:
    """Same rule as ``build_task_token._obo_opt_in_ok`` (Q-2 = A): ``enabled``
    exactly True AND a NON-EMPTY list of workflow ids. Kept here so a
    non-opted-in stack never pays for a mint or an audit row; the mint
    re-checks it itself, so the two can never drift apart in behaviour."""
    if not isinstance(on_behalf_of, dict):
        return False
    if on_behalf_of.get("enabled") is not True:
        return False
    ids = on_behalf_of.get("allowed_workflow_ids")
    return isinstance(ids, list) and len(ids) > 0


def _token_facts(token: Optional[str]):
    """``(jti, call_ref)`` read back from a token MOD just signed (unverified:
    we are the signer). Only the ids — never the token — may be logged or
    stored, same rule as ``routers/stack_call._token_jti``."""
    if not token:
        return None, None
    try:
        seg = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)))
        jti = claims.get("jti")
        call_ref = claims.get("call_ref")
        return (str(jti)[:64] if jti else None,
                str(call_ref)[:64] if call_ref else None)
    except Exception:  # noqa: BLE001
        return None, None


def _audit_mint(db, *, caller, stack, service: str, sub: Optional[str],
                sub_kind: Optional[str], jti: Optional[str],
                call_ref: Optional[str], obo_cfg, result: str,
                deny_reason: Optional[str], ttl_seconds: int,
                key_id: Optional[int] = None) -> None:
    """One audit row per mint attempt past the opt-in check. FAIL-OPEN (see
    module docstring): a failed write is logged and swallowed, the call still
    goes through with the header when the token was minted."""
    try:
        details: Dict[str, Any] = {
            "stack_id": int(stack.id),
            "service": service,
            "sub": sub,
            "sub_kind": sub_kind,
            "tenant_id": int(stack.tenant_id),
            "ttl_seconds": int(ttl_seconds),
            "result": result,
            "deny_reason": deny_reason,
            "allowed_workflow_ids_count": (
                len(obo_cfg.get("allowed_workflow_ids") or [])
                if isinstance(obo_cfg, dict)
                and isinstance(obo_cfg.get("allowed_workflow_ids"), list) else None),
        }
        if jti:
            details["jti"] = jti
        if call_ref:
            details["call_ref"] = call_ref
        if key_id is not None:
            # F-1: the mint row records the key ROW ID (never key material) so
            # the mint -> call -> use trail can be re-checked by key.
            details["key_id"] = int(key_id)
        db.add(models.AuditEvent(
            tenant_id=(caller.tenant_id if caller is not None
                       else int(stack.tenant_id)),
            user_id=(caller.id if caller is not None else None),
            event_name=OBO_MINT_EVENT, details=details))
        db.commit()
    except Exception:  # noqa: BLE001 — audit must never break the call
        db.rollback()
        logger.exception("stack_obo_mint: audit write failed (fail-open)")
