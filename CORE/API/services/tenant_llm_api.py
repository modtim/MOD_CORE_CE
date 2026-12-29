"""GX.S5 (launch-completion-megaplan Group X) — tenant LLM endpoint.

An OpenAI-compatible chat-completions endpoint for tenants:

    POST /v1/llm/chat/completions    (CE; `stream: true` via SSE passthrough)
    GET  /v1/llm/models              list the models this tenant can use

The `model` in a request names a model the tenant's own Persistent
Stacks serve (resolved through the SAME machinery every other LLM
consumer uses: `llm_idle.served_models` for the served names,
`routers.ai_config._stack_custom_base_url` for the reachable base URL —
no second resolver written here).

Edition seam (GX.S0): the single-model endpoint is CE. METERING +
quotas are metered, resolved through the existing `usage_metering`
capability (the same entitlement axis `dependencies.require_entitlement`
and services.email_send_api reuse) — no new capability invented. CE
tenants still get the request-size + per-minute rate limits, just not
the monthly-token quota or the per-call usage record.

Usage records are METADATA ONLY (model, engine-reported token counts,
latency, status) — prompt / completion text is NEVER persisted.
"""
from __future__ import annotations

import contextvars
import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

import models
from utils.http_errors import internal_http_error

logger = logging.getLogger(__name__)

# PAID seam — the capability that entitles metering + quotas. Reused from
# the entitlement catalogue rather than inventing a new one: `usage_metering`
# is the platform's "metered usage logging" axis, exactly what S5 metering
# is. CE tenants route + serve fine but are not metered/quotas'd.
METERING_CAPABILITY = "usage_metering"

# Backend call timeout (seconds). Long enough for a full local-LLM
# generation, short enough that a dead backend fails the request instead
# of hanging the worker thread.
_BACKEND_TIMEOUT_S = 180.0

#: FX.151 p4b — the tenant whose SSRF allowlist applies to the current
#: backend call. Set by the entry points (`chat_completion` /
#: `chat_completion_stream`) and read by the `_http_post` seam, so the seam's
#: test-contract signature stays `(url, json, stream)`. Context-local, so two
#: concurrent requests for different tenants never share an allowlist.
_request_tenant_id: "contextvars.ContextVar[Optional[int]]" = (
    contextvars.ContextVar("fx151_p4b_tenant_llm_tenant_id", default=None))

#: BUILD-MODEL-ENDPOINT-AUTH-113 — the bearer key the NEXT backend call must
#: carry, or None when the serving stack does not opt in (`x-mod.model_auth`)
#: or has no key yet. Set by the entry points and read by the `_http_post`
#: seam, exactly like the tenant id above: the seam's signature is a TEST
#: CONTRACT (`(url, json, stream)`, patched by ~10 test files), so the key
#: cannot become a new parameter. Context-local, so two concurrent calls for
#: different tenants never share a key. The value is NEVER logged, never
#: returned by a route, never written to a DB row.
_request_model_key: "contextvars.ContextVar[Optional[str]]" = (
    contextvars.ContextVar("model_endpoint_auth_key", default=None))

#: 12-19.MESH-CLOUD-ANCHOR-MOD-RUN — the mesh-relay hop the NEXT backend call
#: must ride, or None to dial the backend directly. A model served by a REMOTE
#: worker the API cannot reach (a cloud-only box behind the headwind anchor) is
#: unreachable over the same-site LAN fallback the resolver hands back; the relay
#: (services.mesh_relay) dials it over the tailnet instead. Set by the chat entry
#: point and read by the `_http_post` seam, exactly like the two above: the seam's
#: signature is a TEST CONTRACT (`(url, json, stream)`), so the hop cannot become
#: a new parameter. Carries `(relay_base_url, claim_headers)`; context-local, so
#: concurrent calls never share a hop. The claim signature is never logged.
_request_relay: "contextvars.ContextVar[Optional[Tuple[str, dict]]]" = (
    contextvars.ContextVar("llm_model_relay_hop", default=None))


def get_tenant(db: Session, tenant_id: int) -> Optional[models.Tenant]:
    """The tenant row (used for the entitlement check). Routers stay free of
    raw `db.query` — this is the service-side accessor."""
    return db.query(models.Tenant).filter(
        models.Tenant.id == tenant_id).first()


def has_metering(db: Session, tenant: Optional[models.Tenant]) -> bool:
    """Metered seam — True when the tenant's license entitles LLM metering +
    quotas (the monthly-token quota, per-call usage rows). CE tenants get
    routing + size/rate limits only. Fail-open to False on resolver errors
    (same posture as services.email_send_api.has_delivery_tracking)."""
    from utils import entitlements
    try:
        es = entitlements.get_entitlements(db, tenant)
        return entitlements.evaluate_feature(
            METERING_CAPABILITY, es).allowed
    except Exception as e:  # noqa: BLE001
        logger.warning("tenant_llm_api: entitlement check failed: %s", e)
        return False


# ---------------------------------------------------------------------------
# Platform settings (DB-backed, group "llm" — registered in
# services/platform_settings.py). Never env.
# ---------------------------------------------------------------------------

def _ce_quota_unlimited() -> bool:
    """CE only: the monthly LLM token quota is UNLIMITED (owner 11-13 13:33).

    The CE entitlement stub grants `usage_metering` (only HA_CONTROL_PLANE is
    denied), so `has_metering` is True in CE and a finite
    `llm.monthly_token_quota` platform SETTING would otherwise arm a real quota
    for a CE user. Same posture as utils/rate_limiter._ce_raise_plan_limit:
    lazy import of the shared edition probe, an erroring probe is PAID.
    """
    try:
        from utils.paid_import import is_ce_edition
        return bool(is_ce_edition())
    except Exception:  # noqa: BLE001
        return False


def _limits(db: Session, tenant_id: Optional[int]) -> Dict[str, Any]:
    from services import platform_settings
    return {
        "max_request_bytes": int(platform_settings.get_setting(
            "llm.max_request_bytes", db, tenant_id)),
        "rate_per_minute": int(platform_settings.get_setting(
            "llm.rate_limit_per_minute", db, tenant_id)),
        "monthly_token_quota": int(platform_settings.get_setting(
            "llm.monthly_token_quota", db, tenant_id)),
    }


def _rate_limited(tenant_id: int, limits: Dict[str, Any]) -> bool:
    """True when the tenant is over the per-minute cap. Uses the shared
    Redis sliding-window limiter (utils.rate_limiter); a Redis outage
    degrades to open (same posture as every other limiter)."""
    from utils.rate_limiter import check_rate_limit
    # FIX-CE-UNLIMITED-B1: <= 0 is the CE "unlimited" sentinel.
    if int(limits["rate_per_minute"]) <= 0:
        return False
    ok, _remaining, _reset = check_rate_limit(
        f"tenant_llm:{tenant_id}",
        max_requests=limits["rate_per_minute"],
        window_seconds=60,
        raise_on_limit=False,
    )
    return not ok


def _month_tokens_used(db: Session, tenant_id: int) -> int:
    """Total (prompt+completion) tokens this tenant used this calendar
    month, from the metering records. 0 for CE (they write no rows)."""
    now = datetime.now(timezone.utc)
    since = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    row = db.query(func.coalesce(
        func.sum(models.TenantLlmCall.prompt_tokens
                 + models.TenantLlmCall.completion_tokens), 0)).filter(
        models.TenantLlmCall.deleted_at.is_(None),
        models.TenantLlmCall.tenant_id == tenant_id,
        models.TenantLlmCall.created_at >= since,
    ).one()
    return int(row[0] or 0)


# ---------------------------------------------------------------------------
# Model resolution — reuse the existing LLM machinery, never a second copy.
# ---------------------------------------------------------------------------

def _stack_served_models(stack) -> List[str]:
    # 2400GX-ceLLM — served names come from services.stack_model_endpoint, a
    # CE-allowed module. llm_idle is no longer a PAID seam for this.
    from services.stack_model_endpoint import served_models
    try:
        return served_models(stack)
    except Exception as e:  # noqa: BLE001
        logger.debug("served_models failed for stack %s: %s",
                     getattr(stack, "id", "?"), e)
        return []


def _stack_base_url(stack, db: Session,
                    model: Optional[str] = None) -> Optional[str]:
    # 2400GX-ceLLM — the CE shim now resolves on BOTH editions: utils.tool_config
    # .stack_custom_base_url calls services.stack_model_endpoint directly.
    from utils.tool_config import stack_custom_base_url
    try:
        return stack_custom_base_url(stack, db, model=model)
    except Exception as e:  # noqa: BLE001
        logger.debug("base_url failed for stack %s: %s",
                     getattr(stack, "id", "?"), e)
        return None


def _model_status(st) -> str:
    """30.6.7 c7-a4 — derived model status for the models list:
      * running — the stack is actively serving (`stack_wake._active_statuses()`,
        the same ACTIVE_STACK_STATUSES `_derive_stack_state` in
        routers/persistent_stacks/_shared.py:3612 uses; that router helper is
        NOT imported — routers -> services would be a layering inversion);
      * waking  — desired_state == "running" but not yet serving;
      * sleeping — off / stopped. Lead vet: the overlay's `waiting` state
        (off with a task held for capacity) maps here too, because no wake is
        in flight;
      * stopped — any lookup failure (never raises)."""
    try:
        from services import stack_wake
        status = getattr(st, "status", None)
        desired = getattr(st, "desired_state", None)
        if status in set(stack_wake._active_statuses()):
            return "running"
        if desired == "running":
            return "waking"
        return "sleeping"
    except Exception as e:  # noqa: BLE001
        logger.debug("tenant_llm_api: model status derivation failed: %s", e)
        return "stopped"


def list_models(db: Session, tenant_id: int) -> List[Dict[str, Any]]:
    """Every model this tenant can call: the union of served model names
    across the tenant's Persistent Stacks (any status — a stopped stack is
    still listed so the app knows its own model names; the call itself 503s
    while the stack is not running)."""
    from crud.persistent_stacks_domain import list_stacks_by_tenant
    from utils.paid_import import optional_paid
    _cap = optional_paid("services.capacity_llm_layer")  # None on CE: no-op hook
    # Persistent Stacks CRUD is CE (GT.D5) — no PAID seam here.
    stacks = list_stacks_by_tenant(db, tenant_id)
    out: List[Dict[str, Any]] = []
    seen: Dict[str, Dict[str, Any]] = {}
    for st in stacks:
        for name in _stack_served_models(st):
            entry = seen.get(name)
            if entry is None:
                entry = {"id": name, "object": "model", "owned_by": "mod"}
                seen[name] = entry
                out.append(entry)
            entry["stack_id"] = st.id
            entry["stack_name"] = st.name
            entry["stack_status"] = st.status
            entry["status"] = _model_status(st)
            entry["keep_running"] = bool(getattr(st, "keep_running", False))
            if _cap is not None:
                _cap.decorate_model_entry(entry, st, name)
    return out


def _alias_rewrite(db: Session, tenant_id: int, body: dict):
    """CAP-13 (PAID, optional): a tenant alias in `body["model"]` becomes the
    served model it points at. No module (CE) / no alias = unchanged."""
    try:
        from services import model_aliases
    except ImportError:
        return body.get("model"), body
    return model_aliases.rewrite_body(db, tenant_id, body)


def _ordered_stacks(stacks, tenant_id: int, model: str):
    """GAP-ROUTE-PIN-SAME-NAME (paid, optional): with two stacks serving one
    model name, the role-pinned running stack comes first. CE / no paid module
    = the list unchanged."""
    from utils.paid_import import optional_paid
    mod = optional_paid("services.capacity_routing")
    if mod is None:
        return stacks
    try:
        return mod.order_stacks(list(stacks), tenant_id, model)
    except Exception:  # noqa: BLE001 - ordering must never fail a call
        return stacks


def _resolve_model(db: Session, tenant_id: int,
                   model: str) -> Tuple[Optional[str], str, List[str]]:
    """Resolve `model` to (base_url, model_name) for the tenant.

    Returns (base_url, model_name, available). `base_url` is None when the
    model is known (some stack serves it) but no reachable endpoint is
    available right now — the caller 503s. When NO stack serves it, returns
    (None, model, available) with base_url None AND model not in available —
    the caller 404s. `available` is the tenant's model list for the error."""
    from crud.persistent_stacks_domain import list_stacks_by_tenant
    # Persistent Stacks CRUD is CE (GT.D5) — no PAID seam here.
    stacks = list_stacks_by_tenant(db, tenant_id)
    available = [m["id"] for m in list_models(db, tenant_id)]
    for st in _ordered_stacks(stacks, tenant_id, model):
        served = _stack_served_models(st)
        if model not in served:
            continue
        # A stopped stack has no live endpoint — a stale mesh entry must not
        # be dialed; report it as "model known, backend not up" (503 path).
        if st.status != "running":
            return None, model, available
        base_url = _stack_base_url(st, db, model=model)
        return base_url, model, available
    return None, model, available


def _record_usage(db: Session, *, tenant_id: int, user_id: Optional[int],
                  app_id: Optional[int], model: str,
                  usage: Optional[Dict[str, Any]], latency_ms: int,
                  status: str,
                  api_key_id: Optional[int] = None) -> None:
    """Best-effort metering row (PAID seam only). METADATA ONLY — never
    prompt/completion text. Swallows its own errors: losing a usage row is a
    reporting gap, not an outage; it must never fail a successful call.

    BUILD-LLM-CHAT-RECORDING-113: `api_key_id` is the id of the key that made
    the call (id only, never key material), so the metering row answers WHICH
    credential was used — the same attribution the conversation row carries."""
    try:
        u = usage or {}
        pt = u.get("prompt_tokens", 0) or 0
        ct = u.get("completion_tokens", 0) or 0
        row = models.TenantLlmCall(
            tenant_id=tenant_id,
            app_id=app_id,
            user_id=user_id,
            api_key_id=api_key_id,
            model=model,
            prompt_tokens=int(pt),
            completion_tokens=int(ct),
            latency_ms=latency_ms,
            status=status,
        )
        db.add(row)
        db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("tenant_llm_api: usage record failed: %s", e)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


def _stack_id_for(db: Session, tenant_id: int, model: str) -> Optional[int]:
    """Which of the CALLER's stacks served this call (BUILD-LLM-CHAT-RECORDING-113).

    Same tenant-scoped lookup `_resolve_model` used, so the recorded row names
    the tenant's own stack and can never point at another tenant's. Best-effort:
    a failure here records NULL rather than losing the conversation.
    """
    try:
        st = _serving_stack(db, tenant_id, model)
        return int(st.id) if st is not None and st.id is not None else None
    except Exception:  # noqa: BLE001
        return None


def _record_conversation(db: Session, *, tenant_id: int,
                         user_id: Optional[int], app_id: Optional[int],
                         api_key_id: Optional[int], request_id: Optional[str],
                         model: str, endpoint: str, stream: bool,
                         body: dict, response: Any,
                         usage: Optional[Dict[str, Any]], latency_ms: int,
                         status: str,
                         error: Optional[Dict[str, Any]] = None) -> Optional[int]:
    """BUILD-LLM-CHAT-RECORDING-113 (owner Tim 12-02: "all data going through
    MOD MUST be logged. PERIOD") — the conversation row, written on the same
    path as `_record_usage` but ALWAYS: unlike metering, this write is NOT
    gated by the `usage_metering` capability, has no per-tenant opt-out and
    is never default-off. CE writes it too.

    Best-effort like `_record_usage`: it swallows its own errors and the
    recording service counts each failure loudly
    (`conversation_recording.record_failures()`), so a broken log can never
    break a model call — and a silent break can never hide.
    """
    from services import conversation_recording as _cr
    _conv_recorded.set(True)
    _extras_record(db, tenant_id=tenant_id, api_key_id=api_key_id, app_id=app_id,
                   model=model, endpoint=endpoint, stream=stream, status=status,
                   usage=usage, latency_ms=latency_ms)
    return _cr.record_call(
        db, tenant_id=tenant_id, user_id=user_id, app_id=app_id,
        api_key_id=api_key_id, request_id=request_id, model=model,
        stack_id=_stack_id_for(db, tenant_id, model),
        endpoint=endpoint, stream=stream, body=body, response=response,
        usage=usage, latency_ms=latency_ms, status=status, error=error)


def _extras_mod():
    """Paid per-call extras (services.llm_call_extras); None on CE / when absent."""
    from utils.paid_import import optional_paid
    return optional_paid("services.llm_call_extras")


def _extras_record(db, **kw) -> None:
    """One extras row per finished call (tokens incl. cached, hints, TTFT, status).
    Paid only; best effort; never raises."""
    try:
        ex = _extras_mod()
        if ex is not None:
            ex.record(db, **kw)
    except Exception:  # noqa: BLE001
        pass


def _extras_backend_start() -> None:
    try:
        ex = _extras_mod()
        if ex is not None:
            ex.mark_backend_start()
    except Exception:  # noqa: BLE001
        pass


def _extras_capture():
    try:
        ex = _extras_mod()
        return ex.capture() if ex is not None else None
    except Exception:  # noqa: BLE001
        return None


def _extras_restore(c) -> None:
    try:
        ex = _extras_mod()
        if ex is not None and c is not None:
            ex.restore(c)
    except Exception:  # noqa: BLE001
        pass


def _extras_first_byte() -> None:
    try:
        ex = _extras_mod()
        if ex is not None:
            ex.mark_first_byte()
    except Exception:  # noqa: BLE001
        pass


def _extras_status(code) -> None:
    try:
        ex = _extras_mod()
        if ex is not None:
            ex.set_http_status(code)
    except Exception:  # noqa: BLE001
        pass


# True once ANY conversation row has been attempted for the current call, so a
# wrapper that catches an HTTPException knows whether the call is already on
# record (a backend failure records itself) or was rejected BEFORE the backend
# (404 / 413 / 429 / model-auth 503 / wake 503) and still needs its row.
_conv_recorded: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "llm_conv_recorded", default=False)

# Longest single un-terminated SSE line kept while waiting for its newline.
_SSE_LINE_MAX = 1 << 20

_REJECT_CLASS = {
    404: "model_not_found", 413: "request_too_large",
    422: "invalid_request", 429: "rate_or_quota_limited",
    503: "model_unavailable",
}


def _reject_error(exc: HTTPException) -> Dict[str, Any]:
    """{"class","http_status"[, "detail"]} for a call refused before the backend."""
    out: Dict[str, Any] = {
        "class": _REJECT_CLASS.get(exc.status_code, f"http_{exc.status_code}"),
        "http_status": exc.status_code}
    d = exc.detail
    if isinstance(d, dict):
        d = d.get("error") or d.get("code")
    if isinstance(d, str):
        out["detail"] = d[:200]
    return out


def _record_rejected(db: Session, *, tenant_id: int, user_id: Optional[int],
                     app_id: Optional[int], api_key_id: Optional[int],
                     request_id: Optional[str], body: dict, endpoint: str,
                     stream: bool, exc: HTTPException) -> None:
    """m8 — "ALL data through MOD MUST be logged": a call refused before it
    reached the backend still leaves a row (status=rejected + error class)."""
    if _conv_recorded.get():
        return
    try:
        _record_conversation(
            db, tenant_id=tenant_id, user_id=user_id, app_id=app_id,
            api_key_id=api_key_id, request_id=request_id,
            model=str((body or {}).get("model") or ""), endpoint=endpoint,
            stream=stream, body=body or {}, response=None, usage=None,
            latency_ms=0, status="rejected", error=_reject_error(exc))
    except Exception as e:  # noqa: BLE001 — never mask the real HTTP error
        logger.warning("tenant_llm_api: rejected-call record failed: %s", e)


def _precheck(db: Session, *, tenant_id: int, tenant, body: dict) -> Dict[str, Any]:
    """CE + PAID shared pre-flight: request size, per-minute rate, and the
    PAID-only monthly token quota. Raises 413/429 on breach. Returns the
    limits bundle (reused by the caller for metering)."""
    limits = _limits(db, tenant_id)

    size = len(json.dumps(body).encode("utf-8"))
    if size > limits["max_request_bytes"]:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Request body too large ({size} bytes); the platform "
                   f"limit is {limits['max_request_bytes']} bytes.",
        )
    if _rate_limited(tenant_id, limits):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="LLM rate limit exceeded. Try again shortly.",
            headers={"Retry-After": "60",
                     "X-RateLimit-Limit": str(limits["rate_per_minute"])},
        )
    # PAID only — CE is not metered/quotas'd (no usage rows, no quota).
    # FIX-CE-TENANT-LLM-API-QUOTA (owner 11-13 13:33): CLAMP to unlimited in CE.
    # The CE entitlement stub grants `usage_metering`, so `has_metering` is True
    # there; without this clamp a finite `llm.monthly_token_quota` platform
    # SETTING would arm a real quota for a CE user. Paid is unchanged (the probe
    # is False there, and an erroring probe is paid).
    limits["metered"] = has_metering(db, tenant)
    if (limits["metered"] and not _ce_quota_unlimited()
            and limits["monthly_token_quota"] > 0):
        used = _month_tokens_used(db, tenant_id)
        if used >= limits["monthly_token_quota"]:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"LLM token usage limit reached for this period. "
                       f"({used}/{limits['monthly_token_quota']} tokens).",
                headers={"Retry-After": "3600"},
            )
    return limits


# ---------------------------------------------------------------------------
# The backend call — passthrough to the stack's OpenAI-compatible endpoint.
# ---------------------------------------------------------------------------

def _backend_url(base_url: str, path: str = "/v1/chat/completions") -> str:
    return f"{base_url.rstrip('/')}{path}"


def _node_name_from_url(base_url: str) -> str:
    """Extract a human-readable node/stack identifier from the base URL."""
    try:
        from urllib.parse import urlparse
        host = urlparse(base_url).hostname or "unknown"
        return host
    except Exception:  # noqa: BLE001
        return "unknown"


def _request_body_bytes(body: dict) -> int:
    """JSON-serialised body size in bytes. Safe: no secrets in the body dict."""
    try:
        return len(json.dumps(body).encode("utf-8"))
    except Exception:  # noqa: BLE001
        return 0


def _audit_after_call(db: Session, tenant_id: int, base_url: str,
                      model: str, body: dict, response_bytes: int) -> None:
    """FX.149.p4 — best-effort audit after a completed backend call.

    The audit row is written in its OWN short-lived session (see
    _audit_ai_call); the caller's session is never touched, so `db` is
    unused here on purpose.
    """
    _audit_ai_call(
        tenant_id=tenant_id, model=model,
        request_bytes=_request_body_bytes(body),
        response_bytes=response_bytes,
        key_type=_key_type(base_url),
        node_name=_node_name_from_url(base_url),
        provider=_extract_provider(body),
    )


def _http_post(url: str, body: dict, stream: bool = False):
    """Single HTTP seam for the backend call — the ONLY place this service
    touches the network. Tests monkeypatch this one function (never a real
    GPU call). Returns the requests.Response (caller owns it).

    GSEC FX.151 p1c — external (public) backend URLs route through the SSRF
    guard; internal/loopback Persistent-Stack addresses (on-prem stacks,
    MagicDNS) stay on the direct client so local GPU stacks keep working.

    GSEC FX.151 p4b — the tenant making the call is handed to the guard so
    that tenant's own `security.ssrf_allowlist` (tenant-scope row, FX.151 p3)
    joins the effective allowlist for THIS request. The seam's signature is
    the test contract (tests patch it with a fixed `(url, json, stream)`
    fake), so the tenant travels in the per-request context var set by the
    entry points below rather than as a new parameter.

    12-19.MESH-CLOUD-ANCHOR-MOD-RUN — when the request carries a relay hop
    (`_request_relay`, set by the chat entry point for a model served by a
    cloud-only remote worker), the URL is rewritten to the relay and the signed
    claim rides as headers; the relay dials the worker's tailnet address. The
    relay host is a single-label internal name, so it stays on the direct
    client below (never the SSRF guard) — the same posture `stack_call` uses.
    """
    from utils import egress_policy, safe_http
    # BUILD-MODEL-ENDPOINT-AUTH-113 — a stack that opted in (`x-mod.model_auth`)
    # REQUIRES the key: the proxy sends `Authorization: Bearer <key>` on BOTH
    # the non-stream and the stream call, on the internal (mesh/loopback) path
    # and the SSRF-guarded external path alike. The key travels in the context
    # var above (the seam's `(url, json, stream)` signature is a test contract),
    # is read ONLY from the caller's own tenant's stack row, and is never
    # logged, never echoed, never persisted — same posture as the audit rows
    # below, which record bytes/provider only.
    _key = _request_model_key.get()
    _hdr = {"Authorization": f"Bearer {_key}"} if _key else None
    # 12-19.MESH-CLOUD-ANCHOR-MOD-RUN — ride the mesh relay when this request
    # carries a hop. Rewrite to the relay base, keep the backend's path (the
    # claim was signed over that exact path, and the relay re-checks it against
    # the request it receives), and merge the claim headers UNDER any bearer key
    # so a model that also opted into `x-mod.model_auth` still authenticates.
    _relay = _request_relay.get()
    if _relay:
        _relay_base, _claim = _relay
        from urllib.parse import urlparse
        url = _relay_base + (urlparse(url).path or "/")
        _hdr = {**_claim, **(_hdr or {})}
    if egress_policy.url_is_external(url):
        return safe_http.post(url, json=body, stream=stream,
                              tenant_id=_request_tenant_id.get(),
                              _ssrf_connect_timeout=_BACKEND_TIMEOUT_S,
                              _ssrf_read_timeout=_BACKEND_TIMEOUT_S,
                              **({"headers": _hdr} if _hdr else {}))
    import requests
    if _hdr:
        return requests.post(url, json=body, timeout=_BACKEND_TIMEOUT_S,
                             stream=stream, headers=_hdr)
    return requests.post(url, json=body, timeout=_BACKEND_TIMEOUT_S,
                         stream=stream)


def _marked_post(url: str, body: dict, stream: bool = False):
    """`_http_post` plus the paid per-call extras marks (backend dial start and the
    backend's HTTP status). A no-op wrapper on CE. Looks `_http_post` up at call
    time so the test seam that patches it keeps working. It marks the ACTUAL dial,
    so time spent queued in the chat-first scheduler counts as pre-backend time."""
    _extras_backend_start()
    resp = _http_post(url, body, stream)
    _extras_status(getattr(resp, "status_code", None))
    return resp


def _gated_post(sched, db: Session, tenant_id: int, model: str, url: str,
                body: dict, stream: bool = False):
    """The chat call, through the optional paid scheduler. `sched` is None on CE
    and whenever chat-first mode is off: then this is `_http_post` unchanged
    (looked up at call time, so tests that patch the seam still work)."""
    if sched is None:
        return _marked_post(url, body, stream)
    return sched.post(_marked_post, url, body, stream, db=db,
                      tenant_id=tenant_id, model=model)


# ---------------------------------------------------------------------------
# FX.149.p4 — audit row per external AI call (append-only, never fails the
# call). Fields: provider, tenant, node, bytes, key_type (platform | byok).
# ---------------------------------------------------------------------------

_PROVIDER_ALIASES: Dict[str, str] = {
    "openai_compatible": "openai",
    "anthropic_compatible": "anthropic",
    "google_compatible": "google",
    "cohere_compatible": "cohere",
    "groq_compatible": "groq",
    "mistral_compatible": "mistral",
    "bedrock_compatible": "bedrock",
    "vertex_compatible": "vertex",
}


def _extract_provider(body: dict) -> str:
    """Best-effort provider name from the request body or model name.

    Only metadata is logged — never prompt content, keys or tokens.
    """
    # Direct provider field if the caller set one.
    provider = (body.get("provider") or "").strip()
    if provider:
        return _PROVIDER_ALIASES.get(provider.lower(), provider)

    # Infer from model name (e.g. "gpt-4o", "claude-3-5-sonnet", etc.)
    model = (body.get("model") or "").lower()
    if any(k in model for k in ("gpt-", "o1-", "o3-", "chatgpt-")):
        return "openai"
    if any(k in model for k in ("claude-", "anthropic")):
        return "anthropic"
    if any(k in model for k in ("gemini-", "groq-", "llama-", "mistral-", "codestral-")):
        return "google" if "gemini" in model else "other"
    return "unknown"


def _key_type(url: str) -> str:
    """Platform key for local/internal endpoints; BYOK for public providers."""
    from utils import egress_policy
    return "byok" if egress_policy.url_is_external(url) else "platform"


def _audit_ai_call(*, tenant_id: int, model: str,
                   request_bytes: int, response_bytes: int,
                   key_type: str, node_name: Optional[str],
                   provider: str) -> None:
    """Append-only audit row, written in its OWN short-lived session.

    Never raises — the AI call must always succeed regardless of whether the
    audit write lands. The audit is a side channel: it must NOT reuse the
    caller's session, because committing there would flush the caller's
    half-done work early and a rollback on a failed audit write would
    discard that pending work (and on the stream path the caller's session
    may already be closed). Mirrors the side-channel pattern used by
    llm_metering / audit_archive: open SessionLocal(), commit, close.
    """
    try:
        from database import SessionLocal
        audit_db = SessionLocal()
    except Exception as e:  # noqa: BLE001
        logger.warning("FX.149 audit session unavailable for %s/%s: %s",
                       tenant_id, model, e)
        return
    try:
        row = models.AuditEvent(
            tenant_id=tenant_id,
            event_name="external_ai_call",
            details={
                "provider": provider,
                "model": model,
                "node": node_name or "unknown",
                "request_bytes": request_bytes,
                "response_bytes": response_bytes,
                "key_type": key_type,
            },
        )
        audit_db.add(row)
        audit_db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("FX.149 audit write failed for %s/%s: %s",
                       tenant_id, model, e)
        try:
            audit_db.rollback()
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            audit_db.close()
        except Exception:  # noqa: BLE001
            pass


def _down_detail(model: str, base_url: str, exc: Optional[str] = None) -> str:
    d = (f"Model '{model}' is not reachable right now "
         f"(endpoint {base_url or 'unresolved'} is down or has no route). "
         f"Start its stack and retry.")
    if exc:
        d += f" Last error: {exc}"
    return d


# ---------------------------------------------------------------------------
# 30.6.7 (c7-a3) — wake-on-demand (CE)
# A request for a model the tenant's OWN stopped stack serves wakes that stack
# through services/stack_wake.ensure_stack_ready, waits inline for at most
# `llm.model_wake_inline_wait_seconds` (DB-backed, never a header/body knob),
# then answers 503 `model_waking` + Retry-After. The CALLER node (c7-a5) owns
# the total `llm.model_wake_timeout_seconds` budget — a request is never held
# that long. No stack/host/base_url internals ever reach the 503.
# ---------------------------------------------------------------------------

# In-flight wake waiters (S2: bounded). A module-level lock + counter so a
# stopped stack can never pile up request threads; the counter is released in
# `finally` on EVERY path (including exceptions).
_WAKE_LOCK = threading.Lock()
_wake_waiters = 0


def _retry_after_s(value: Any, default: int) -> str:
    """Retry-After seconds as a string, clamped to 1..60."""
    try:
        v = int(value)
    except Exception:  # noqa: BLE001
        v = default
    return str(min(60, max(1, v)))


def _serving_stack(db: Session, tenant_id: int, model: str):
    """The CALLER's own stack that serves `model`, or None. Same lookup
    machinery as `_resolve_model` (`list_stacks_by_tenant` + `_stack_served_models`)
    so the wake targets exactly the row the resolver would have used — and
    only the caller's tenant (S1: tenant isolation)."""
    from crud.persistent_stacks_domain import list_stacks_by_tenant
    for st in _ordered_stacks(list_stacks_by_tenant(db, tenant_id), tenant_id, model):
        if model in _stack_served_models(st):
            return st
    return None


def _model_key_for(db: Session, tenant_id: int, model: str):
    """BUILD-MODEL-ENDPOINT-AUTH-113 — (declared, key) for the CALLER's own stack
    that serves `model`.

    `declared` is True when that stack opts in (`x-mod.model_auth: true` on any
    of its services); `key` is its vault value. Tenant-pinned: the stack row
    comes from `list_stacks_by_tenant(db, tenant_id)` — the SAME tenant-scoped
    lookup `_resolve_model` used to pick the base URL — so another tenant's key
    can never be read or sent here. Returns (False, None) for a stack that does
    not opt in: the call is byte-identical to today's.
    """
    from crud.persistent_stacks_domain import list_stacks_by_tenant
    from services import model_endpoint_auth as _mae
    for st in list_stacks_by_tenant(db, tenant_id):
        if model not in _stack_served_models(st):
            continue
        if not _mae.model_auth_declared(st.compose_spec):
            return False, None
        return True, _mae.read_model_auth_key(st)
    return False, None


def _model_auth_or_503(db: Session, tenant_id: int, model: str) -> Optional[str]:
    """The bearer key for this call, or None when the stack needs none.

    A stack that declares `x-mod.model_auth` but whose key cannot be read is a
    CAPACITY/CONFIG gap, not a caller error: 503 with the same `model_waking`
    shape the wake path already uses (the caller retries after the deploy that
    provisions the key), never a silent unauthenticated dial — that is the hole
    this workstream exists to close.
    """
    declared, key = _model_key_for(db, tenant_id, model)
    if declared and not key:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_down_detail(model, None),
            headers=_wake_headers(db, tenant_id, "60"))
    return key


def _model_service_for(stack, model: str) -> Optional[str]:
    """The compose service that serves `model` in this stack, or None.

    12-19.MESH-CLOUD-ANCHOR-MOD-RUN — the relay hop needs the SERVICE (and its
    declared host port) the model is served by, which `build_claim` signs. Same
    per-service precedence `stack_model_endpoint.served_models` uses, so the
    relay dials the SAME service the resolver routed at. A stack whose model
    lives under no named service yields None and the caller keeps its direct
    dial."""
    from services import stack_model_endpoint as sme
    for svc, spec in ((stack.compose_spec or {}).get("services") or {}).items():
        if sme.served_model_for_service(spec) == model:
            return svc
    return None


def _relay_hop(db: Session, tenant_id: int, model: str, path: str):
    """The mesh-relay hop for `model`, or None to dial the backend directly.

    12-19.MESH-CLOUD-ANCHOR-MOD-RUN — mirrors `stack_call_shared._relay_for`: the
    target/port come ONLY from DB rows (the tenant-pinned stack + the hosting
    worker's tailnet address), HMAC-signed per call, so the relay can only dial
    what this row declared. Returns `(relay_base_url, claim_headers)` or None.

    Gated to CLOUD-enrolled workers on purpose. A worker that reports a cloud
    tailnet IP is a remote box reached via the headwind anchor — exactly the
    1.x-group case the same-site LAN fallback cannot reach. Site-tailnet workers
    that share the manager's LAN keep today's direct path, so turning the relay
    on never reroutes a model that already works. None everywhere else (relay
    off, embedded worker, no cloud IP, no declared port, no secret) leaves the
    call exactly as it was."""
    try:
        from services import mesh_relay, app_routing
    except ImportError:  # CE tree without the relay module
        return None
    try:
        if not mesh_relay.relay_configured(db=db):
            return None
        st = _serving_stack(db, tenant_id, model)
        if st is None or app_routing.is_embedded_worker(st):
            return None
        # Cloud gate: only a worker that reports a CLOUD tailnet address rides
        # the relay for a model call (the remote/1.x case the LAN fallback misses).
        if not mesh_relay.worker_cloud_ip(st, db):
            return None
        svc = _model_service_for(st, model)
        if not svc:
            return None
        claim = mesh_relay.build_claim(st, svc, None, "POST", path, db=db)
        if not claim:
            return None
        return (mesh_relay.relay_base_url(),
                mesh_relay.claim_headers(claim, "POST", path))
    except Exception as e:  # noqa: BLE001 — a relay lookup failure must never
        # break the call: fall back to the direct dial (today's behaviour).
        logger.debug("tenant_llm_api: relay hop unavailable for %s: %s", model, e)
        return None


def _wake_headers(db: Session, tenant_id: int, retry_after: str) -> Dict[str, str]:
    """Headers for a `model_waking` 503 (30.6.7 c7-a4, Lead 10-27).

    Besides Retry-After, every such 503 carries
    `X-Model-Wake-Budget-Seconds: <llm.model_wake_timeout_seconds>` — the TOTAL
    budget the caller node (c7-a5 `stack-model-call`) may spend waiting across
    retries. Without this header that platform setting would be dead config:
    the node's `MODEL_WAKE_TIMEOUT_SECONDS` var is optional, and when unset it
    reads this header (else 600). Never raises: a settings lookup failure just
    omits the header, and the node falls back to its own 600."""
    headers = {"Retry-After": retry_after}
    try:
        from services import platform_settings
        budget = platform_settings.get_setting(
            "llm.model_wake_timeout_seconds", db=db)
        headers["X-Model-Wake-Budget-Seconds"] = str(int(budget))
    except Exception as e:  # noqa: BLE001
        logger.debug("tenant_llm_api: wake budget lookup failed: %s", e)
    return headers


def _wake_or_503(db: Session, *, tenant_id: int,
                 user_id: Optional[int] = None, model: str) -> str:
    """`_wake_or_503_base`, with the optional capacity-pools layer (paid) adding
    X-MOD-State / ETA to a `model_waking` 503. Without that layer (CE) this is
    the base function unchanged."""
    from utils.paid_import import optional_paid
    _cap = optional_paid("services.capacity_llm_layer")
    if _cap is None:
        return _wake_or_503_base(db, tenant_id=tenant_id, user_id=user_id,
                                 model=model)
    try:
        return _wake_or_503_base(db, tenant_id=tenant_id, user_id=user_id,
                                 model=model)
    except HTTPException as exc:
        raise _cap.enrich_waking(exc, db, tenant_id, model) from None


def _wake_or_503_base(db: Session, *, tenant_id: int,
                      user_id: Optional[int] = None, model: str) -> str:
    """Wake the tenant's stopped model stack and return a reachable base_url.

    Runs ONLY in the "model known but base_url is None" branch. Returns the
    base_url once the stack is up (the caller then dials the backend exactly
    as before). Raises 503 otherwise: the OLD "start its stack" detail when
    nothing can be woken / the wake itself failed (exception text logged,
    never returned — S5), and `model_waking` + Retry-After when the wake was
    issued but the stack is not up inside the inline window (held / cap /
    deadline). Exactly ONE `ensure_stack_ready` per request (S2)."""
    global _wake_waiters
    from services import platform_settings
    from services.stack_wake import StackRef, ensure_stack_ready

    inline_wait = int(platform_settings.get_setting(
        "llm.model_wake_inline_wait_seconds", db, tenant_id))
    cap = int(platform_settings.get_setting(
        "llm.wake_wait_max_concurrent", db, tenant_id))

    row = _serving_stack(db, tenant_id, model)
    if row is None:
        # Nothing of THIS tenant serves it — the pre-c7-a3 503, unchanged.
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_down_detail(model, None))

    with _WAKE_LOCK:
        # FIX-CE-UNLIMITED-LLM-WAKE-WAIT: cap 0 = no cap (never refuses).
        if cap > 0 and _wake_waiters >= cap:
            over_cap = True
        else:
            _wake_waiters += 1
            over_cap = False
    if over_cap:
        # S2: capacity is the issue — do NOT wake, answer at once.
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="model_waking",
            headers=_wake_headers(db, tenant_id,
                                  _retry_after_s(inline_wait, 1)))

    try:
        ref = StackRef(key=row.name, stack_name=row.name,
                       tenant_id=tenant_id, family="llm")
        try:
            res = ensure_stack_ready(db, ref, actor=user_id, wait=False)
            db.commit()  # the wake may have written rows
        except Exception as e:  # noqa: BLE001
            logger.warning("tenant_llm_api: wake of stack %s failed: %s",
                           getattr(row, "id", "?"), e)
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=_down_detail(model, None)) from None

        if getattr(res, "held", False):
            # Won't fit: capacity, not a failure. Next call retries the wake.
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="model_waking",
                headers=_wake_headers(db, tenant_id, "60"))

        if inline_wait <= 0:
            # 0 = never wait inline: wake, then tell the caller to retry.
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="model_waking",
                headers=_wake_headers(db, tenant_id,
                                      _retry_after_s(10, 10)))

        deadline = time.monotonic() + inline_wait  # computed ONCE
        while time.monotonic() < deadline:
            db.rollback()  # S3: no DB transaction open across a sleep
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(1.0, remaining))
            db.expire_all()
            base_url, _name, _avail = _resolve_model(db, tenant_id, model)
            if base_url is not None:
                return base_url

        # Deadline passed: the stack is waking (or was woken elsewhere) but not
        # reachable yet. `EnsureResult` (stack_wake.py:200) carries no ETA
        # field (ready/woke/held/stack_id/host/reason), so the retry hint is
        # the fixed 10 s, clamped.
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="model_waking",
            headers=_wake_headers(db, tenant_id,
                                  _retry_after_s(10, 10)))
    finally:
        with _WAKE_LOCK:
            _wake_waiters -= 1


def _reset_request_context(key_token, tenant_token) -> None:
    """F-2: reset BOTH request-scoped context vars even on an early exit
    (404/422/503 before the old `.set()` line). Use the token returned by
    `.set()`, exactly like `pin_run_task_tenant` does for the tenant pin.

    12-19.MESH-CLOUD-ANCHOR-MOD-RUN — the relay hop is a plain per-request value
    (None at request start), so it is cleared with a bare `.set(None)` here — the
    same no-token posture `_conv_recorded` uses — rather than a third token every
    wrapper would have to thread through. Every caller of this helper (chat,
    stream, embeddings, rerank) therefore starts each request hop-free."""
    try:
        if key_token is not None:
            _request_model_key.reset(key_token)
    finally:
        try:
            if tenant_token is not None:
                _request_tenant_id.reset(tenant_token)
        finally:
            _request_relay.set(None)


def chat_completion(db: Session, *, tenant_id: int, user_id: Optional[int],
                    app_id: Optional[int], tenant, body: dict,
                    api_key_id: Optional[int] = None,
                    request_id: Optional[str] = None, sched=None) -> dict:
    """Non-streaming chat completion (CE). Returns the backend's OpenAI
    response dict (choices + usage). Unknown model -> 404 (lists available);
    known-but-down model -> 503 (names the model).

    BUILD-LLM-CHAT-RECORDING-113: `api_key_id` / `request_id` are the caller's
    attribution (the verified key row id and the x-request-id), passed down by
    the route — never re-derived from headers here."""
    _key_token = _request_model_key.set(None)
    _tenant_token = _request_tenant_id.set(tenant_id)
    _conv_recorded.set(False)
    try:
        return _chat_completion_inner(db, tenant_id=tenant_id, user_id=user_id,
                                      app_id=app_id, tenant=tenant, body=body,
                                      api_key_id=api_key_id, request_id=request_id,
                                      sched=sched)
    except HTTPException as _e:
        _record_rejected(db, tenant_id=tenant_id, user_id=user_id,
                         app_id=app_id, api_key_id=api_key_id,
                         request_id=request_id, body=body, endpoint="chat",
                         stream=False, exc=_e)
        raise
    finally:
        _reset_request_context(_key_token, _tenant_token)


def _json_or_record(db: Session, resp, *, tenant_id: int,
                    user_id: Optional[int], app_id: Optional[int],
                    api_key_id: Optional[int], request_id: Optional[str],
                    model: str, endpoint: str, body: dict, latency: int):
    """`resp.json()` for a backend 200. A body that is not JSON is a 502 to the
    caller AND a recorded failure row (error class non_json_response) — it used
    to escape as an unhandled error with nothing on record."""
    try:
        return resp.json()
    except ValueError:
        _record_conversation(
            db, tenant_id=tenant_id, user_id=user_id, app_id=app_id,
            api_key_id=api_key_id, request_id=request_id, model=model,
            endpoint=endpoint, stream=False, body=body, response=None,
            usage=None, latency_ms=latency, status="failed",
            error={"class": "non_json_response", "http_status": 502})
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            detail=f"Model backend returned a non-JSON response for "
                   f"'{model}'.")


def _chat_completion_inner(db: Session, *, tenant_id: int, user_id: Optional[int],
                           app_id: Optional[int], tenant, body: dict,
                           api_key_id: Optional[int] = None,
                           request_id: Optional[str] = None, sched=None) -> dict:
    """Non-streaming chat, inner body (see the public wrapper above)."""
    model = body.get("model")
    if not model:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="model is required.")
    model, body = _alias_rewrite(db, tenant_id, body)  # CAP-13 (optional)
    base_url, _model_name, available = _resolve_model(db, tenant_id, model)
    if base_url is None and model not in available:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail={"error": "model not found", "model": model,
                    "available_models": available})
    if base_url is None:
        # 30.6.7 c7-a3: wake the tenant's own stopped stack, wait inline for
        # at most llm.model_wake_inline_wait_seconds, else 503 model_waking.
        # In the stream path this runs before any byte is yielded.
        base_url = _wake_or_503(db, tenant_id=tenant_id, user_id=user_id,
                                model=model)

    _request_tenant_id.set(tenant_id)  # FX.151 p4b: this tenant's allowlist
    # BUILD-MODEL-ENDPOINT-AUTH-113 — a stack that opted in REQUIRES the key:
    # resolve it for THIS tenant's own stack before the call, and fail closed
    # (never dial the model port unauthenticated) when the stack promised a key
    # but it cannot be read.
    _request_model_key.set(_model_auth_or_503(db, tenant_id, model))
    # 12-19.MESH-CLOUD-ANCHOR-MOD-RUN — a model served by a cloud-only remote
    # worker is unreachable over the LAN fallback the resolver handed back; ride
    # the mesh relay instead. None for every other model (relay off, site/LAN
    # worker, no claim) leaves the call exactly as it was. The path signed here
    # is the SAME path `_backend_url` appends below — what the relay re-checks
    # against the request it receives — so a mismatch can never silently dial.
    _request_relay.set(_relay_hop(db, tenant_id, model, "/v1/chat/completions"))
    limits = _precheck(db, tenant_id=tenant_id, tenant=tenant, body=body)
    start = time.monotonic()
    try:
        resp = _gated_post(sched, db, tenant_id, model,
                           _backend_url(base_url), body)
    except Exception as e:  # noqa: BLE001
        if sched is not None and isinstance(e, HTTPException):
            raise  # the scheduler's 503 (model_busy / model_preempted), answered as is
        if limits.get("metered"):
            _record_usage(db, tenant_id=tenant_id, user_id=user_id,
                          app_id=app_id, model=model, usage=None,
                          latency_ms=0, status="failed",
                          api_key_id=api_key_id)
        # ALWAYS recorded (no capability gate): the request text + the failure.
        _record_conversation(db, tenant_id=tenant_id, user_id=user_id,
                             app_id=app_id, api_key_id=api_key_id,
                             request_id=request_id, model=model,
                             endpoint="chat", stream=False, body=body,
                             response=None, usage=None, latency_ms=0,
                             status="failed")
        raise internal_http_error(status.HTTP_503_SERVICE_UNAVAILABLE, "Model backend unavailable", e) from e
    latency = int((time.monotonic() - start) * 1000)
    try:
        if resp.status_code >= 400:
            resp_bytes = int(resp.headers.get("content-length", 0) or 0)
            if limits.get("metered"):
                _record_usage(db, tenant_id=tenant_id, user_id=user_id,
                              app_id=app_id, model=model, usage=None,
                              latency_ms=latency, status="failed",
                              api_key_id=api_key_id)
            _record_conversation(db, tenant_id=tenant_id, user_id=user_id,
                                 app_id=app_id, api_key_id=api_key_id,
                                 request_id=request_id, model=model,
                                 endpoint="chat", stream=False, body=body,
                                 response=None, usage=None, latency_ms=latency,
                                 status="failed")
            _audit_after_call(db, tenant_id, base_url, model, body, resp_bytes)
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                detail=f"Model backend returned {resp.status_code} for "
                       f"'{model}'.")
        data = _json_or_record(
            db, resp, tenant_id=tenant_id, user_id=user_id, app_id=app_id,
            api_key_id=api_key_id, request_id=request_id, model=model,
            endpoint="chat", body=body, latency=latency)
        resp_bytes = int(resp.headers.get("content-length", 0) or 0)
        if not resp_bytes:
            resp_bytes = len(json.dumps(data).encode("utf-8")) if data else 0
    finally:
        resp.close()
    if limits.get("metered"):
        _record_usage(db, tenant_id=tenant_id, user_id=user_id, app_id=app_id,
                      model=model, usage=data.get("usage"),
                      latency_ms=latency, status="success",
                      api_key_id=api_key_id)
    _record_conversation(db, tenant_id=tenant_id, user_id=user_id, app_id=app_id,
                         api_key_id=api_key_id, request_id=request_id,
                         model=model, endpoint="chat", stream=False, body=body,
                         response=data, usage=data.get("usage"),
                         latency_ms=latency, status="success")
    _audit_after_call(db, tenant_id, base_url, model, body, resp_bytes)
    return data


def _json_proxy(db: Session, *, tenant_id: int, user_id: Optional[int],
                app_id: Optional[int], tenant, body: dict, path: str,
                list_response: bool = False,
                api_key_id: Optional[int] = None,
                request_id: Optional[str] = None):
    """F-2 wrapper: reset both context vars on every exit, including an early
    404/422/503 before the inner `.set()` line."""
    _key_token = _request_model_key.set(None)
    _tenant_token = _request_tenant_id.set(tenant_id)
    _conv_recorded.set(False)
    try:
        return _json_proxy_inner(db, tenant_id=tenant_id, user_id=user_id,
                                 app_id=app_id, tenant=tenant, body=body,
                                 path=path, list_response=list_response,
                                 api_key_id=api_key_id, request_id=request_id)
    except HTTPException as _e:
        _record_rejected(db, tenant_id=tenant_id, user_id=user_id,
                         app_id=app_id, api_key_id=api_key_id,
                         request_id=request_id, body=body,
                         endpoint="rerank" if list_response else "embeddings",
                         stream=False, exc=_e)
        raise
    finally:
        _reset_request_context(_key_token, _tenant_token)


def _json_proxy_inner(db: Session, *, tenant_id: int, user_id: Optional[int],
                      app_id: Optional[int], tenant, body: dict, path: str,
                      list_response: bool = False,
                      api_key_id: Optional[int] = None,
                      request_id: Optional[str] = None):
    """Shared non-streaming pipeline behind `embeddings` and `rerank`: same as
    `chat_completion` (tenant-pinned `_resolve_model`, wake, model_auth key
    fail-closed 503, `_precheck` size/rate/quota, usage + audit hooks) against
    the stack's own `path`. `list_response=True` is for a backend that answers
    with a bare JSON list (TEI `/rerank`): it is returned as-is (no `usage` to
    meter) and any other shape is a 502. No new caps."""
    model = body.get("model")
    if not model:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="model is required.")
    model, body = _alias_rewrite(db, tenant_id, body)  # CAP-13 (optional)
    base_url, _model_name, available = _resolve_model(db, tenant_id, model)
    if base_url is None and model not in available:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail={"error": "model not found", "model": model,
                    "available_models": available})
    if base_url is None:
        base_url = _wake_or_503(db, tenant_id=tenant_id, user_id=user_id,
                                model=model)
    _request_tenant_id.set(tenant_id)
    _request_model_key.set(_model_auth_or_503(db, tenant_id, model))
    limits = _precheck(db, tenant_id=tenant_id, tenant=tenant, body=body)
    # "embeddings" for /v1/embeddings, "rerank" for /rerank — the label the
    # conversation row carries (BUILD-LLM-CHAT-RECORDING-113).
    endpoint = "rerank" if list_response else "embeddings"
    start = time.monotonic()
    try:
        resp = _marked_post(_backend_url(base_url, path), body)
    except Exception as e:  # noqa: BLE001
        if limits.get("metered"):
            _record_usage(db, tenant_id=tenant_id, user_id=user_id,
                          app_id=app_id, model=model, usage=None,
                          latency_ms=0, status="failed",
                          api_key_id=api_key_id)
        _record_conversation(db, tenant_id=tenant_id, user_id=user_id,
                             app_id=app_id, api_key_id=api_key_id,
                             request_id=request_id, model=model,
                             endpoint=endpoint, stream=False, body=body,
                             response=None, usage=None, latency_ms=0,
                             status="failed")
        raise internal_http_error(status.HTTP_503_SERVICE_UNAVAILABLE, "Model backend unavailable", e) from e
    latency = int((time.monotonic() - start) * 1000)
    try:
        if resp.status_code >= 400:
            resp_bytes = int(resp.headers.get("content-length", 0) or 0)
            if limits.get("metered"):
                _record_usage(db, tenant_id=tenant_id, user_id=user_id,
                              app_id=app_id, model=model, usage=None,
                              latency_ms=latency, status="failed",
                              api_key_id=api_key_id)
            _record_conversation(db, tenant_id=tenant_id, user_id=user_id,
                                 app_id=app_id, api_key_id=api_key_id,
                                 request_id=request_id, model=model,
                                 endpoint=endpoint, stream=False, body=body,
                                 response=None, usage=None, latency_ms=latency,
                                 status="failed")
            _audit_after_call(db, tenant_id, base_url, model, body, resp_bytes)
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                detail=f"Model backend returned {resp.status_code} for "
                       f"'{model}'.")
        data = _json_or_record(
            db, resp, tenant_id=tenant_id, user_id=user_id, app_id=app_id,
            api_key_id=api_key_id, request_id=request_id, model=model,
            endpoint=endpoint, body=body, latency=latency)
        if list_response:
            normalised = _rerank_list_or_none(data, body)
            if normalised is None:
                raise HTTPException(
                    status.HTTP_502_BAD_GATEWAY,
                    detail=f"Model backend returned an unexpected response "
                           f"shape for '{model}'.")
            data = normalised
        resp_bytes = int(resp.headers.get("content-length", 0) or 0)
        if not resp_bytes:
            resp_bytes = len(json.dumps(data).encode("utf-8")) if data else 0
    finally:
        resp.close()
    if limits.get("metered"):
        _record_usage(db, tenant_id=tenant_id, user_id=user_id, app_id=app_id,
                      model=model, usage=(None if list_response else data.get("usage")),
                      latency_ms=latency, status="success",
                      api_key_id=api_key_id)
    _record_conversation(db, tenant_id=tenant_id, user_id=user_id, app_id=app_id,
                         api_key_id=api_key_id, request_id=request_id,
                         model=model, endpoint=endpoint, stream=False, body=body,
                         response=data,
                         usage=(None if list_response else data.get("usage")),
                         latency_ms=latency, status="success")
    _audit_after_call(db, tenant_id, base_url, model, body, resp_bytes)
    return data


def embeddings(db: Session, *, tenant_id: int, user_id: Optional[int],
               app_id: Optional[int], tenant, body: dict,
               api_key_id: Optional[int] = None,
               request_id: Optional[str] = None) -> dict:
    """POST /v1/llm/embeddings (BUILD-STACKCALL-MODEL-AUTH-AND-EMBEDDINGS-113)
    against the stack's `/v1/embeddings` (llama.cpp, vLLM, TEI).

    BUILD-LLM-CHAT-RECORDING-113: the input text is recorded (size-capped) with
    the vector counts/dimensions of the reply — never the float vectors."""
    return _json_proxy(db, tenant_id=tenant_id, user_id=user_id,
                       app_id=app_id, tenant=tenant, body=body,
                       path="/v1/embeddings",
                       api_key_id=api_key_id, request_id=request_id)


def _rerank_list_or_none(data, body: dict):
    """Normalise a `/rerank` answer to the TEI list the route serves, or None
    (the caller turns None into a 502 with no upstream body echoed).

    (a) A bare JSON list (TEI) is returned unchanged.
    (b) A vLLM pooling/classifier object `{"results": [...]}` is flattened:
    each item must carry an int `index` and a numeric `relevance_score`; its
    other keys pass through as extras and upstream order is kept. `document`
    (vLLM: `{"text": ...}`) becomes the text string only when the caller asked
    `return_documents`, and is dropped otherwise."""
    if isinstance(data, list):
        return data
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return None
    want_docs = bool(body.get("return_documents"))
    out = []
    for item in data["results"]:
        if not isinstance(item, dict):
            return None
        idx, score = item.get("index"), item.get("relevance_score")
        if not (isinstance(idx, int) and not isinstance(idx, bool)):
            return None
        if not (isinstance(score, (int, float)) and not isinstance(score, bool)):
            return None
        norm = {k: v for k, v in item.items() if k != "document"}
        if want_docs and "document" in item:
            doc = item["document"]
            if isinstance(doc, dict):
                doc = doc.get("text")
            if isinstance(doc, str):
                norm["document"] = doc
        out.append(norm)
    return out


def rerank(db: Session, *, tenant_id: int, user_id: Optional[int],
           app_id: Optional[int], tenant, body: dict,
           api_key_id: Optional[int] = None,
           request_id: Optional[str] = None) -> list:
    """POST /v1/llm/rerank (LLM-RERANK-ROUTE): TEI-style `/rerank` against the
    tenant's own model stack. Same pipeline and limits as embeddings; the
    backend's answer is normalised to the list shape (bare TEI list, or a vLLM
    `{"results": [...]}` object; see `_rerank_list_or_none`).

    BUILD-LLM-CHAT-RECORDING-113: the query + documents are recorded (size-capped)
    with the ranked index/score list of the reply."""
    return _json_proxy(db, tenant_id=tenant_id, user_id=user_id,
                       app_id=app_id, tenant=tenant, body=body,
                       path="/rerank", list_response=True,
                       api_key_id=api_key_id, request_id=request_id)


def chat_completion_stream(db: Session, *, tenant_id: int, user_id: Optional[int],
                           app_id: Optional[int], tenant, body: dict,
                           api_key_id: Optional[int] = None,
                           request_id: Optional[str] = None, sched=None):
    """F-2 wrapper: reset both context vars on every exit (including an early
    404/503 before the inner `.set()` line) before any byte is yielded."""
    _key_token = _request_model_key.set(None)
    _tenant_token = _request_tenant_id.set(tenant_id)
    _conv_recorded.set(False)
    try:
        return _chat_completion_stream_inner(
            db, tenant_id=tenant_id, user_id=user_id, app_id=app_id,
            tenant=tenant, body=body, api_key_id=api_key_id,
            request_id=request_id, sched=sched)
    except HTTPException as _e:
        _record_rejected(db, tenant_id=tenant_id, user_id=user_id,
                         app_id=app_id, api_key_id=api_key_id,
                         request_id=request_id, body=body, endpoint="chat",
                         stream=True, exc=_e)
        raise
    finally:
        _reset_request_context(_key_token, _tenant_token)


def _chat_completion_stream_inner(db: Session, *, tenant_id: int,
                                  user_id: Optional[int],
                                  app_id: Optional[int], tenant, body: dict,
                                  api_key_id: Optional[int] = None,
                                  request_id: Optional[str] = None, sched=None):
    """Streaming chat completion (CE) — SSE passthrough. Yields the backend's
    raw `text/event-stream` chunks. `stream: true` is forced onto the body.
    Metering (PAID) records a row on stream end with whatever `usage` the
    final chunk carried (OpenAI only sends it when `stream_options` asks for
    it; absent -> 0 tokens, which is an acceptable best-effort gap).

    BUILD-LLM-CHAT-RECORDING-113: the SAME loop now also reassembles
    `choices[].delta.content` into the final reply text and takes
    `finish_reason` from the last chunk that carries one, so a streamed
    conversation is recorded in full. The reassembly is strictly best-effort:
    any parse hiccup leaves the text empty and the row still writes, and the
    bytes yielded to the client are byte-for-byte unchanged."""
    model = body.get("model")
    if not model:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="model is required.")
    model, body = _alias_rewrite(db, tenant_id, body)  # CAP-13 (optional)
    base_url, _model_name, available = _resolve_model(db, tenant_id, model)
    if base_url is None and model not in available:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail={"error": "model not found", "model": model,
                    "available_models": available})
    if base_url is None:
        # 30.6.7 c7-a3: wake the tenant's own stopped stack, wait inline for
        # at most llm.model_wake_inline_wait_seconds, else 503 model_waking.
        # In the stream path this runs before any byte is yielded.
        base_url = _wake_or_503(db, tenant_id=tenant_id, user_id=user_id,
                                model=model)

    _request_tenant_id.set(tenant_id)  # FX.151 p4b: this tenant's allowlist
    # BUILD-MODEL-ENDPOINT-AUTH-113 — same fail-closed key resolution as the
    # non-stream path, BEFORE any byte is yielded (the stream must not start
    # unauthenticated and then fail mid-body).
    _request_model_key.set(_model_auth_or_503(db, tenant_id, model))
    limits = _precheck(db, tenant_id=tenant_id, tenant=tenant, body=body)
    body = dict(body)
    body["stream"] = True
    start = time.monotonic()
    try:
        resp = _gated_post(sched, db, tenant_id, model,
                           _backend_url(base_url), body, True)
    except Exception as e:  # noqa: BLE001
        if sched is not None and isinstance(e, HTTPException):
            raise  # the scheduler's 503 (model_busy / model_preempted), answered as is
        if limits.get("metered"):
            _record_usage(db, tenant_id=tenant_id, user_id=user_id,
                          app_id=app_id, model=model, usage=None,
                          latency_ms=0, status="failed",
                          api_key_id=api_key_id)
        _record_conversation(db, tenant_id=tenant_id, user_id=user_id,
                             app_id=app_id, api_key_id=api_key_id,
                             request_id=request_id, model=model,
                             endpoint="chat", stream=True, body=body,
                             response=None, usage=None, latency_ms=0,
                             status="failed")
        raise internal_http_error(status.HTTP_503_SERVICE_UNAVAILABLE, "Model backend unavailable", e) from e

    if resp.status_code >= 400:
        resp_bytes = int(resp.headers.get("content-length", 0) or 0)
        resp.close()
        if limits.get("metered"):
            _record_usage(db, tenant_id=tenant_id, user_id=user_id,
                          app_id=app_id, model=model, usage=None,
                          latency_ms=0, status="failed",
                          api_key_id=api_key_id)
        _record_conversation(db, tenant_id=tenant_id, user_id=user_id,
                             app_id=app_id, api_key_id=api_key_id,
                             request_id=request_id, model=model,
                             endpoint="chat", stream=True, body=body,
                             response=None, usage=None, latency_ms=0,
                             status="failed")
        _audit_after_call(db, tenant_id, base_url, model, body, resp_bytes)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            detail=f"Model backend returned {resp.status_code} for "
                   f"'{model}'.")

    _stream_bytes: List[int] = [0]  # mutable accumulator for generator closure
    # BUILD-LLM-CHAT-RECORDING-113 — the reassembled reply + last finish_reason
    # seen, so the stream's conversation can be recorded on stream end.
    _stream_text: List[str] = [""]
    _finish_reason: List[Optional[str]] = [None]
    # m9 — the live buffers are BOUNDED: reply text is kept only up to the
    # recording byte cap (utf-8 bytes, same limit the stored row uses), the
    # rest is counted and the row is marked truncated; a single SSE line with
    # no newline is dropped past _SSE_LINE_MAX. Memory per stream is O(cap).
    try:
        from services import conversation_recording as _cr_cfg
        _text_cap = int(_cr_cfg._settings(db, tenant_id)["max_stored_bytes"])
    except Exception:  # noqa: BLE001 — a settings read never stops a stream
        _text_cap = 65536
    _text_bytes: List[int] = [0]       # bytes of reply text kept
    _text_full: List[int] = [0]        # bytes of reply text seen
    _stream_trunc: List[bool] = [False]
    # SSE lines do not respect chunk boundaries: a `data:` line can straddle two
    # chunks, so the parse keeps the trailing partial line buffered. (The old
    # usage-only parse had the same limitation and simply missed those blocks;
    # for a recording the reassembly must be reliable, so it buffers.)
    _sse_buf: List[str] = [""]

    def _consume_line(line: str, usage: Dict[str, Any]) -> None:
        """Parse ONE complete SSE line: usage block + delta text + finish_reason.
        Best-effort throughout — a malformed line is skipped, never raised."""
        line = line.strip()
        if not line.startswith("data:"):
            return
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            return
        try:
            d = json.loads(payload)
        except Exception:  # noqa: BLE001
            return
        if not isinstance(d, dict):
            return
        u = d.get("usage")
        if isinstance(u, dict):
            usage.update(u)
        for ch in (d.get("choices") or []):
            if not isinstance(ch, dict):
                continue
            delta = ch.get("delta")
            if isinstance(delta, dict):
                piece = delta.get("content")
                if isinstance(piece, str) and piece:
                    pb = piece.encode("utf-8", "ignore")
                    _text_full[0] += len(pb)
                    room = _text_cap - _text_bytes[0]
                    if room >= len(pb):
                        _stream_text[0] += piece
                        _text_bytes[0] += len(pb)
                    else:
                        _stream_trunc[0] = True
                        if room > 0:
                            _stream_text[0] += pb[:room].decode("utf-8", "ignore")
                            _text_bytes[0] += room
            if ch.get("finish_reason"):
                _finish_reason[0] = ch["finish_reason"]

    _xc = _extras_capture()   # paid extras context: the generator runs in another context

    def _gen():
        _extras_restore(_xc)
        usage: Dict[str, Any] = {}
        st = "success"
        try:
            for chunk in resp.iter_content(chunk_size=None):
                if chunk:
                    if not _stream_bytes[0]:
                        _extras_restore(_xc)   # each next() may run in a fresh context copy
                        _extras_first_byte()   # paid: time to first token
                    _stream_bytes[0] += len(chunk)
                    # Best-effort: pull `usage` from any chunk that carries it,
                    # and (BUILD-LLM-CHAT-RECORDING-113) accumulate the delta
                    # text + the last finish_reason. A parse hiccup on either
                    # leaves the value as-is; the client's bytes are untouched.
                    try:
                        txt = chunk.decode("utf-8", "ignore")
                        if "data:" in txt:
                            # Buffer the tail: an SSE line can straddle two
                            # chunks, so only COMPLETE lines are parsed here.
                            pending = _sse_buf[0] + txt
                            lines = pending.splitlines()
                            # the last element is a partial line ONLY when the
                            # chunk did not end on a newline; keep it buffered.
                            if pending.endswith(("\n", "\r")):
                                _sse_buf[0] = ""
                            else:
                                _sse_buf[0] = lines.pop() if lines else ""
                                if len(_sse_buf[0]) > _SSE_LINE_MAX:
                                    _sse_buf[0] = ""   # bound memory
                                    _stream_trunc[0] = True
                            for line in lines:
                                _consume_line(line, usage)
                    except Exception:  # noqa: BLE001
                        pass
                    yield chunk
        except GeneratorExit:
            # The client went away mid-stream (the server closes the generator):
            # a partial reply, NOT a success.
            st = "cancelled"
            raise
        except Exception:  # noqa: BLE001
            st = "failed"
            raise
        finally:
            _extras_restore(_xc)   # the finalizing next() runs in its own context copy
            resp.close()
            # Flush any buffered tail so a final line without a trailing newline
            # is still parsed before the record is written.
            try:
                if _sse_buf[0]:
                    _consume_line(_sse_buf[0], usage)
                    _sse_buf[0] = ""
            except Exception:  # noqa: BLE001
                pass
            latency = int((time.monotonic() - start) * 1000)
            if limits.get("metered"):
                _record_usage(db, tenant_id=tenant_id, user_id=user_id,
                              app_id=app_id, model=model, usage=usage,
                              latency_ms=latency, status=st,
                              api_key_id=api_key_id)
            # ALWAYS recorded: the reassembled reply (never a break in the
            # stream — this runs after the last byte is already yielded).
            _record_conversation(
                db, tenant_id=tenant_id, user_id=user_id, app_id=app_id,
                api_key_id=api_key_id, request_id=request_id, model=model,
                endpoint="chat", stream=True, body=body,
                response={"stream_text": _stream_text[0],
                          "finish_reason": _finish_reason[0],
                          "stream_truncated": bool(_stream_trunc[0]),
                          "stream_full_bytes": _text_full[0],
                          "partial": st != "success"},
                usage=usage, latency_ms=latency, status=st)
            _audit_after_call(db, tenant_id, base_url, model, body,
                              _stream_bytes[0])

    return _gen()
