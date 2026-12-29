"""BUILD-STACK-CALL-NODE-1129 — the through-MOD stack-call core, shared by the
route and the workflow node.

Design (DESIGN-STACK-CALL-NODE-AND-REPORTBACK-1129 Q1): `routers/stack_call.py`
held one route plus its reusable pieces (`_upstream_base`, `_declared_port`,
`_relay_for`, the caller-token mint, `_audit`). They are MOVED here unchanged and
BOTH consumers call this module: the route (`/{stack_id}/services/{service}/call/{path}`)
and the new "Stack Service Call" workflow node. One resolver, one tenant pin, one
audit posture, no second network edge and no HTTP hop between them.

Nothing here changes the route's behaviour: the route keeps its own body reading,
path normalisation, header filtering and STREAMING response; the node keeps its
own buffered envelope. The caps are the route's constants (64 MiB body / 5 s
connect / 300 s read / 3600 s stream deadline) and are re-exported by the router
under their old names so existing tests that patch `stack_call.MAX_BODY_BYTES`
still hit the value the route actually reads.

Reused seams (no second resolver/signer):
  * tenant pin + read     services.persistent_stacks_shared_service.get_owned_stack
                          (cross-tenant id -> 404, never 403)
  * upstream resolution   services.app_routing.resolve_upstream (stack-service)
  * caller identity       services.http_triggers.mint_call_token
  * mesh relay            services.mesh_relay (remote-worker stacks)
"""
from __future__ import annotations

import base64
import json
import time
from types import SimpleNamespace
from typing import Any, Dict, Optional

import httpx
from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

import models
from product_names import themed_logger

logger = themed_logger(__name__, 'stacks')

MAX_BODY_BYTES = 64 * 1024 * 1024
CONNECT_TIMEOUT_S = 5.0
READ_TIMEOUT_S = 300.0
MAX_STREAM_S = 3600.0
STACK_CALL_TOKEN_TTL_S = 120  # Q-6: one in-flight call; trigger fires keep 300

_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "host", "content-length",
})
_REQ_ALLOW = frozenset({"content-type", "accept", "accept-language", "user-agent"})
_REQ_X_DENY_PREFIX = (
    "x-mod-", "x-forwarded-",
    "x-user", "x-tenant", "x-auth", "x-remote-", "x-end-user", "x-identity",
    "x-principal", "x-subject", "x-oidc", "x-jwt",
    "x-ms-client-principal", "x-goog-authenticated", "x-amzn-oidc",
    "x-real-user", "x-email", "x-group", "x-role", "x-acting-as",
    "x-on-behalf-of", "x-impersonate", "x-original-user", "x-admin",
    "x-is-admin", "x-customer", "x-account", "x-org", "x-client-cert",
    "x-ssl-client",
    "x-actor", "x-caller", "x-owner", "x-permission", "x-uid", "x-sub",
    "x-whoami",
)
_REQ_X_DENY = frozenset({"x-api-key", "x-real-ip"})
_RESP_DROP = frozenset({"set-cookie", "set-cookie2", "server", "x-powered-by",
                        "content-encoding",
                        # F-4: an upstream echoing the request secret must
                        # never hand it back to the caller in a response header.
                        "authorization", "x-mod-route-token"})


def _client_factory() -> httpx.AsyncClient:
    """Seam for tests. No redirect following (a 3xx is passed to the caller)."""
    return httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(
        READ_TIMEOUT_S, connect=CONNECT_TIMEOUT_S))


def _normalize_path(path: str, raw: str = "") -> str:
    """400 on anything that could steer the call off the resolved service."""
    from urllib.parse import unquote
    if (path or "").startswith("/") or (raw or "").startswith("/"):
        raise HTTPException(status_code=400, detail="Invalid call path")
    cands = [path or "", raw or "", unquote(raw or ""), unquote(unquote(raw or ""))]
    for c in cands:
        low = c.lower()
        if ("\\" in c or "\x00" in c or "@" in c or "://" in c or "%00" in low
                or "%5c" in low or "%2f" in low or c.startswith("//")):
            raise HTTPException(status_code=400, detail="Invalid call path")
        if any(seg in ("..", ".") for seg in c.split("/")):
            raise HTTPException(status_code=400, detail="Invalid call path")
    return "/" + (path or "").lstrip("/")


def _declared_port(stack: models.PersistentStack, service: str) -> Optional[int]:
    spec = stack.compose_spec or {}
    svc = (spec.get("services") or {}).get(service)
    if not isinstance(svc, dict):
        return None
    for key in ("ports", "expose"):
        for item in svc.get(key) or []:
            raw = item.get("target") if isinstance(item, dict) else item
            raw = str(raw).split("/")[0].split(":")[-1]
            if raw.isdigit() and 1 <= int(raw) <= 65535:
                return int(raw)
    # FIX-XMOD-PORTS-DECLARED-1221 — the top-level `x-mod.ports` block is the
    # canonical CONTAINER-SIDE declaration for a stack that publishes no host
    # port: stack_compose_import converts every `ports:` entry into these
    # records and strips the per-service key (GW.1), and `expose:` cannot be
    # used instead on a tailnet-egress stack ("port exposing and the container
    # type network mode"). Without this read such a spec resolved to None
    # here, which skipped the worker-agent dial (the L3 agent-dial claim is
    # signed per port: `agent_db=db if (agent_ok and port)`) and 503'd "Stack
    # service has no routable endpoint" even though the service listens and
    # the agent reaches it on the stack's own network. Same contract as the
    # per-service keys above: a numeric container-side port or None; only
    # `tcp` (or an absent protocol) counts — every dial path from here is
    # HTTP. Garbage records are skipped, never raised on.
    xmod = spec.get("x-mod")
    if isinstance(xmod, dict):
        for rec in xmod.get("ports") or []:
            if not isinstance(rec, dict) or rec.get("service") != service:
                continue
            proto = str(rec.get("protocol") or "tcp").lower().strip()
            if proto != "tcp":
                continue
            target = rec.get("target")
            if isinstance(target, bool):
                continue
            if isinstance(target, str):
                target = int(target) if target.isdigit() else 0
            if isinstance(target, int) and 1 <= target <= 65535:
                return target
    return None


def _token_jti(token: Optional[str]) -> Optional[str]:
    """The ``jti`` of a token MOD just minted (read back, unverified: we are the
    signer). Only the id is returned/recorded, never the token itself."""
    if not token:
        return None
    try:
        seg = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)))
        jti = claims.get("jti")
        return str(jti)[:64] if jti else None
    except Exception:  # noqa: BLE001
        return None


def _identity_claim_enabled(db: Session) -> bool:
    """Platform switch ``stacks.call_identity_claim_enabled`` (default False).
    A settings read failure degrades to OFF (never breaks the call)."""
    try:
        from services import platform_settings as _ps
        return bool(_ps.get_setting("stacks.call_identity_claim_enabled", db=db))
    except Exception:  # noqa: BLE001
        return False


def _stack_identity_claim_opt_in(stack) -> bool:
    """DESIGN-SCARECROW-USER-AUTH-113 — the per-stack ``identity_claim`` opt-in.

    ``PUT /v1/stacks/{id}/caller-identity`` (slice 2b) has stored this top-level
    boolean since 1.1.2 and its read-back asserts it, but NOTHING read it at
    runtime: only the platform-wide switch named the caller, so making one
    tenant's manager stack see WHO calls it required a platform-wide setting
    change. A stack that opted in (top-level ``caller_identity_config.
    identity_claim`` true) now gets the caller claims on its own, so one stack
    can see the caller while every other stack keeps today's token bytes.

    Strictly ``is True``: the setter stores a StrictBool, so a junk/legacy value
    (string, null, missing key, non-dict column) degrades to False — fail
    closed, and never breaks the call.
    """
    try:
        cfg = getattr(stack, "caller_identity_config", None)
        return isinstance(cfg, dict) and cfg.get("identity_claim") is True
    except Exception:  # noqa: BLE001
        return False


def _obo_for_call(db: Session, request, user: models.User,
                  stack, service: str, method: str, path: str,
                  body: bytes) -> tuple:
    """BUILD-OBO-MINT-IN-STACK-CALL-1129 — the OBO delegation token for this
    call, or None. NEVER raises: a refused mint must not fail the call (design
    section 2). Rules: only a ``user`` / ``api_key`` caller (never a
    ``stack_identity`` service principal, never an unknown channel — no
    delegation chains), only for a stack that opted in (top-level
    ``caller_identity_config.on_behalf_of``: ``enabled`` True AND a NON-EMPTY
    ``allowed_workflow_ids``) AND while ``stacks.obo_enabled`` is on. The
    claims come from ``_caller_claims`` (the auth dependency's RESULT, never a
    re-read header). Audit + the token itself live in
    ``services/stack_obo_mint.py``; the token is never logged, only stack_id
    and jti.

    ROUTE-ONLY. The node path uses ``_obo_for_run_user`` instead (BUILD-DOROTHY6-
    PLATFORM-IDENTITY-113): a node has no inbound caller token to delegate, so
    its delegation is minted from the RUN's user row, not from a Request.
    """
    try:
        from services import stack_obo_mint as _obo
    except ImportError:  # CE tree without the mint module
        return None, {}
    try:  # F-5 (FIX-OBO-MINT-REVIEW-1129): _caller_claims reads DB-backed state
        claims = _caller_claims(request, db, user, stack.id, service)
    except Exception:  # noqa: BLE001 — never break the call for a mint hiccup
        return None, {}
    return _obo.mint_for_call(
        db=db, caller=user, stack=stack, service=service, method=method,
        path=path, body=body, sub=claims["sub"], sub_kind=claims["sub_kind"],
        # F-1: the api-key row id from the SAME claims dict, so the mint can
        # emit the key_id claim the OBO run route's expiry re-check needs.
        key_id=claims.get("key_id"))


def _obo_for_run_user(db: Session, user: models.User, stack, service: str,
                      method: str, path: str, body: bytes) -> tuple:
    """BUILD-DOROTHY6-PLATFORM-IDENTITY-113 — the OBO delegation for a call made
    by the "Stack Service Call" WORKFLOW NODE, or None. NEVER raises (same
    posture as ``_obo_for_call``: a refused mint must not fail the call).

    The node has no inbound caller token to delegate, so the subject is the
    RUN's initiating user — ``WorkflowRun.triggered_by_user_id``, a DB row MOD
    wrote when the run started (never a caller-supplied value, never a header,
    never a node-config field). That row is the platform-verified end-user
    identity the line asks for, and the node's own guards already proved it:
    the user EXISTS, is ACTIVE, is NOT a service account and matches the run's
    tenant (node_definitions_domains/stack_service_call.py F-1/F-6).

    Claims are built from that USER row, so they are always
    ``sub="user:<id>"`` / ``sub_kind="user"`` with NO ``key_id`` (F-1: a user
    subject never carries one) — there is no Request, no auth channel and no
    contextvar read on this path. Everything else is the SAME mint the route
    uses: the stack's opt-in gate (``enabled`` True AND a NON-EMPTY
    ``allowed_workflow_ids``), the ``stacks.obo_enabled`` switch, the 120 s TTL
    cap, the fail-open ``stack_obo_mint`` audit row and the never-logged token.
    A stack that did not opt in pays for no mint and writes no row.
    """
    try:
        from services import stack_obo_mint as _obo
    except ImportError:  # CE tree without the mint module
        return None, {}
    try:
        return _obo.mint_for_call(
            db=db, caller=user, stack=stack, service=service, method=method,
            path=path, body=body, sub=f"user:{int(user.id)}", sub_kind="user",
            key_id=None)
    except Exception:  # noqa: BLE001 — never break the call for a mint hiccup
        return None, {}


def _caller_claims(request: Request, db: Session, user: models.User,
                   stack_id: int, service: str) -> Dict[str, Any]:
    """Caller-identity claims for the token (Q-3: user id only, never a name or
    email; Q-7: an API-key call names the key OWNER plus sub_kind=api_key and
    the key id, never any key material)."""
    # The channel and key id come from the auth dependency's RESULT
    # (request.state, written by require_bearer_or_api_key._mark), never from
    # re-reading headers: a user session plus a junk X-API-Key header is a user.
    state = getattr(request, "state", None)
    channel = getattr(state, "auth_channel", None)
    key_id = getattr(state, "auth_api_key_id", None)
    if channel is None:
        # No marker (a dependency override in tests / an auth path that did not
        # mark): contextvar if the platform set one, else "unknown".
        from utils import request_principal as _rp
        channel = _rp.get_channel()
        _k = _rp.get_api_key()
        key_id = getattr(_k, "id", None) if _k is not None else None
    if channel == "stack_identity":
        sub_kind = "service"
    elif channel == "programmatic":
        sub_kind = "api_key"
    elif channel == "interactive":
        sub_kind = "user"
    else:
        sub_kind = "unknown"
    claims: Dict[str, Any] = {
        "sub": f"user:{int(user.id)}", "sub_kind": sub_kind,
        "via": channel if channel in ("interactive", "programmatic",
                                      "stack_identity") else "unknown",
        "stack_id": int(stack_id), "service": service, "scope": "caller.identity",
    }
    if sub_kind == "api_key" and key_id is not None:
        claims["key_id"] = int(key_id)
    return claims


def _audit(db: Session, user: models.User, stack_id: int, service: str,
           method: str, path: str, status: Optional[int],
           bytes_in: int = 0, started: Optional[float] = None,
           caller_jti: Optional[str] = None,
           obo_jti: Optional[str] = None,
           source: Optional[str] = None,
           run_id: Optional[int] = None,
           node_id: Optional[str] = None) -> None:
    try:
        details = {"stack_id": stack_id, "service": service, "method": method,
                   "path": path[:500], "status": status, "bytes_in": bytes_in,
                   "duration_ms": int((time.time() - started) * 1000) if started else None}
        if caller_jti:
            details["caller_jti"] = caller_jti
        if obo_jti:
            # F-2 (FIX-OBO-MINT-REVIEW-1129): the OBO token's jti as a SECOND
            # field, so mint (stack_obo_mint.jti) -> call (this row) -> use
            # (stack_obo_run.jti) joins across the three event names.
            details["obo_jti"] = obo_jti
        if source:
            # BUILD-STACK-CALL-NODE-1129: the SAME event name for the node, so
            # one audit posture covers both consumers; `source` says which one.
            details["source"] = source
            if run_id is not None:
                details["run_id"] = int(run_id)
            if node_id:
                details["node_id"] = str(node_id)[:64]
        db.add(models.AuditEvent(
            tenant_id=user.tenant_id, user_id=user.id, event_name="stack_call",
            details=details,
        ))
        db.commit()
    except Exception:  # noqa: BLE001 — audit must never break the call
        db.rollback()
        logger.exception("stack_call: audit write failed")


def _upstream_base(db: Session, user: models.User, stack_id: int, service: str):
    try:
        from services import app_routing
        from services import persistent_stacks_shared_service as _svc
    except ImportError:  # CE tree without the stack modules
        raise HTTPException(status_code=404, detail="Not found")
    stack = _svc.get_owned_stack(db, stack_id, user)  # tenant pin -> 404
    if service not in ((stack.compose_spec or {}).get("services") or {}):
        raise HTTPException(status_code=404, detail="Stack service not found")
    port = _declared_port(stack, service)
    if not app_routing._stack_running(stack):
        raise HTTPException(status_code=503, detail="Stack is not running")
    route = SimpleNamespace(target_kind="stack-service", stack_service=service,
                            stack_port=port or 0)
    base = app_routing.resolve_upstream(route, stack)
    if not base:
        if not app_routing.is_embedded_worker(stack):
            raise HTTPException(status_code=503, detail=NOT_REACHABLE_NO_PORT)
        raise HTTPException(status_code=503,
                            detail="Stack service has no routable endpoint")
    return stack, base


def _relay_for(db: Session, stack, service: str, port: Optional[int],
               method: str, path: str):
    """The mesh-relay hop for a stack hosted on a REMOTE worker.

    STACK-CALL-MESH-RELAY: the API container has no route to the site tailnet
    (100.96.0.0/12) and cannot resolve MagicDNS, so a remote-worker stack's
    published host port is unreachable from here (the 502). The relay node IS
    reachable — it sits on the private internal network `mod_mesh-relay-net`,
    which only the API joins — and dials the target through its own tailnet
    node. Returns (base_url, claim_headers) or None.

    The target/port come ONLY from DB rows (the tenant-pinned stack row + the
    hosting worker's site address), never from user input, and the pair is
    HMAC-signed per call so the relay can only dial what was declared here.
    """
    try:
        from services import mesh_relay
    except ImportError:  # CE tree without the relay module
        return None
    claim = mesh_relay.build_claim(stack, service, port, method, path, db=db)
    if not claim:
        return None
    return (mesh_relay.relay_base_url(), mesh_relay.claim_headers(claim, method, path))


NOT_REACHABLE_NO_PORT = ("Stack service will not be reachable through MOD: its worker "
                         "is remote and it publishes no host port. Declare "
                         "x-mod.host_ports or enable the mesh relay.")
NOT_REACHABLE_NO_ROUTE = ("Stack service is hosted on a worker this server cannot "
                          "dial directly (not on the same local network). Enable "
                          "the mesh relay to reach it.")


def _remote_dial_base(db: Session, stack, service: str, port: Optional[int]):
    """The direct LAN upstream for a stack on a REMOTE same-site worker when the
    mesh relay did not take the call, or None when nothing changes (embedded
    worker: host-port route as before; relay configured: its own refusal rules
    apply, mesh route stays). Raises a plain 503 sentence when the stack is on a
    remote worker, the relay is off, and no LAN route exists."""
    try:
        from services import app_routing
    except ImportError:  # CE tree without the routing module
        return None
    if app_routing.is_embedded_worker(stack):
        return None
    lan = app_routing.lan_upstream_base(stack, service, port, db)
    if lan:
        return lan
    try:
        from services import mesh_relay
        if mesh_relay.relay_configured(db=db):
            return None
    except ImportError:
        pass
    if app_routing._published_host_port(stack, service, port) is None:
        raise HTTPException(status_code=503, detail=NOT_REACHABLE_NO_PORT)
    raise HTTPException(status_code=503, detail=NOT_REACHABLE_NO_ROUTE)


def _forward_headers(request, token: Optional[str]) -> Dict[str, str]:
    """Filter what the caller may send. `request` is the FastAPI Request for the
    route; the node passes a plain dict (or None) since it has no inbound
    headers - the ONLY header it sets is the Content-Type of its body."""
    out = {}
    items = getattr(request, "headers", None)
    pairs = items.items() if items is not None else (request or {}).items()
    for k, v in pairs:
        lk = k.lower()
        if lk in _REQ_ALLOW or (lk.startswith("x-") and lk not in _REQ_X_DENY
                                and not lk.startswith(_REQ_X_DENY_PREFIX)):
            out[k] = v
    if token:
        out["Authorization"] = "Bearer " + token
    return out


def _response_headers(resp: httpx.Response) -> Dict[str, str]:
    out = {}
    for k, v in resp.headers.items():
        lk = k.lower()
        if lk in _HOP_BY_HOP or lk in _RESP_DROP:
            continue
        if lk == "location" and not (v.startswith("/") and not v.startswith("//")):
            continue
        out[k] = v
    return out


async def call_stack(**kw):
    """BUILD-STACKCALL-BODY-RECORDING-113: the recording wrapper around the core.

    Same keyword-only signature as `_call_stack_core` plus an optional
    ``recorder`` (the route passes the one it already holds; the node gets one
    built here). A refused/failed call (any HTTPException out of the core) is
    recorded `rejected`/`failed` with its error class, then re-raised UNCHANGED.
    A streamed success (the route) is NOT finished here: the route tees the
    reply and finishes the recorder when the stream ends. Recording never
    raises, never alters the exception or the return value.
    """
    from services import stack_call_recording as _scr
    rec = kw.get("recorder")
    if rec is None:
        try:
            _q = kw.get("query")
            rec = _scr.StackCallRecorder(
                user=kw["user"], stack_id=kw["stack_id"], service=kw["service"],
                method=kw.get("method") or "GET", path=kw.get("path") or "",
                request_body=kw.get("body") or b"",
                request=kw.get("obo_request"), source=kw.get("source"),
                run_id=kw.get("run_id"), has_query=bool(_q),
                started=kw.get("started"))
            rec.resolve_cap(kw["db"])
        except Exception:  # noqa: BLE001 — recording never blocks a call
            rec = None
    kw["recorder"] = rec
    try:
        return await _call_stack_core(**kw)
    except HTTPException as exc:
        if rec is not None:
            try:
                rec.reject(exc.status_code, db=kw.get("db"))
            except Exception:  # noqa: BLE001
                pass
        raise


async def _call_stack_core(*, db: Session, user: models.User, stack_id: int,
                     service: str, method: str, path: str, raw_path: str = "",
                     body: bytes = b"", query: Optional[Dict[str, Any]] = None,
                     inbound_headers=None, started: Optional[float] = None,
                     obo_request=None, max_response_bytes: int = 0,
                     client_factory=None, max_body_bytes: int = 0,
                     max_stream_s: float = 0.0,
                     identity_claim_enabled=None, obo_from_run_user: bool = False,
                     source: Optional[str] = None, run_id: Optional[int] = None,
                     node_id: Optional[str] = None, recorder=None):
    """Resolve + mint + relay + send ONE through-MOD stack call.

    Returns ``(stack, base, response, caller_jti, obo_claims)``; the caller owns
    the response's shape (the route streams it, the node buffers it) and MUST
    close it (``resp.aclose()`` then the client). Raises the route's
    ``HTTPException`` for a refused call: 400 bad path, 413 oversized body,
    404 cross-tenant stack / unknown service, 503 stack not running / no
    routable endpoint, 502 upstream unreachable. Every outcome is audited
    against ``user`` (the run's initiating user for the node) under the SAME
    ``stack_call`` event name, tagged ``source`` + ``run_id`` + ``node_id``
    when the caller passes them.

    ``obo_request`` is the FastAPI Request for the ROUTE path only. The node
    passes no Request; it passes ``obo_from_run_user=True`` instead, which mints
    the delegation from the RUN's user row (``_obo_for_run_user``) so an opted-in
    stack receives the same ``X-MOD-On-Behalf-Of`` token the route sends. A caller
    that passes neither mints no OBO token and sends no header. ``max_response_bytes``
    > 0 buffers the response with that cap (the node); 0 keeps the streamed
    response untouched (the route).
    """
    started = time.time() if started is None else started
    method = (method or "GET").upper()
    norm = _normalize_path(path, raw_path)
    # F-2 (REVIEW-STACK-CALL-NODE-1129) — ROUTE REGRESSION GUARD: the old router
    # forwarded `params=list(request.query_params.multi_items())`, so a duplicated
    # key (?a=1&a=2) kept BOTH values. Handing httpx the QueryParams MAPPING
    # collapses it to the last value, so a mapping is always expanded to a list of
    # (key, value) pairs here — the node's QUERY_JSON list of pairs passes through
    # unchanged.
    query_pairs = None
    if query:
        query_pairs = (list(query.multi_items())
                       if hasattr(query, "multi_items") else list(query))
    if len(body or b"") > (max_body_bytes or MAX_BODY_BYTES):
        raise HTTPException(status_code=413, detail="Request body too large")

    # BUILD-INGRESS-STACKCALL-GRANTS-113: default-deny caller grants (route AND
    # node). Runs after the tenant pin (cross-tenant = 404) and before any
    # run-state answer, so an ungranted caller learns nothing about the stack.
    try:
        from services import persistent_stacks_shared_service as _pss
        _tstack = _pss.get_owned_stack(db, stack_id, user)  # tenant pin -> 404
    except ImportError:  # CE tree without the stack modules
        _tstack = None
    if _tstack is not None:
        from services import stack_call_grants as _grants
        try:
            _grants.check_call(db, user, _tstack, request=obo_request,
                               run_id=run_id, source=source, service=service,
                               method=method, path=norm)
        except HTTPException as exc:
            if exc.status_code == 403:
                _audit(db, user, stack_id, service, method, norm, 403,
                       len(body or b""), started, source=source, run_id=run_id,
                       node_id=node_id)
            raise

    try:
        stack, base = _upstream_base(db, user, stack_id, service)
    except HTTPException as exc:
        if exc.status_code == 503:
            _audit(db, user, stack_id, service, method, norm, 503,
                   len(body or b""), started, source=source, run_id=run_id,
                   node_id=node_id)
        raise

    # BUILD-STACKCALL-MODEL-AUTH-AND-EMBEDDINGS-113 — the TARGET service opted in
    # (`x-mod.model_auth: true`): its engine rejects any bearer that is not its
    # per-stack key, so the upstream Authorization must BE that key (read for
    # THIS stack row only, which `_upstream_base` already pinned to the caller's
    # tenant) and the MOD route JWT moves to `X-MOD-Route-Token`. Fail closed:
    # opted in but key unreadable -> 503, nothing is dialed. The key is never
    # logged, audited or returned. A service that did not opt in is untouched.
    model_key = None
    from services import model_endpoint_auth as _mae
    _svc_def = ((stack.compose_spec or {}).get("services") or {}).get(service)
    if _mae._model_auth_flag(_svc_def):
        model_key = _mae.read_model_auth_key(stack)
        if not model_key:
            _audit(db, user, stack_id, service, method, norm, 503,
                   len(body or b""), started, source=source, run_id=run_id,
                   node_id=node_id)
            raise HTTPException(status_code=503,
                                detail="Stack service model key unavailable")

    from services.http_triggers import mint_call_token
    _flag = (identity_claim_enabled if identity_claim_enabled is not None
             else _identity_claim_enabled)
    # DESIGN-SCARECROW-USER-AUTH-113: platform switch OR this stack's own
    # identity_claim opt-in. The per-stack read is NOT routed through the
    # injectable ``identity_claim_enabled`` seam: a test that patches the seam
    # keeps its exact meaning (platform-wide verdict only), and the stack opt-in
    # is always the real DB column read, so no test can switch it off.
    _on = bool(_flag(db)) or _stack_identity_claim_opt_in(stack)
    claims = (_caller_claims(obo_request, db, user, stack.id, service)
              if _on else None)
    token = mint_call_token(tenant_id=user.tenant_id, target_kind="stack",
                            target_id=stack.id, trigger_id=0, body=body,
                            fired_at=int(started),
                            ttl_seconds=STACK_CALL_TOKEN_TTL_S,
                            extra_claims=claims)
    caller_jti = _token_jti(token)

    extra_headers: Dict[str, str] = {}
    relay = _relay_for(db, stack, service, _declared_port(stack, service),
                       method, norm)
    if relay:
        base, extra_headers = relay
    else:
        # 1.1.3 STACK-REMOTE-WORKER-ROUTABLE (option B): no relay hop, so the
        # upstream `resolve_upstream` gave (worker name / mesh name) is a name
        # the API cannot dial. Dial the same-site worker's LAN address + its
        # published host port instead; same tenant-pinned stack row, same audit.
        try:
            _lan = _remote_dial_base(db, stack, service,
                                     _declared_port(stack, service))
        except HTTPException as exc:
            _audit(db, user, stack_id, service, method, norm, exc.status_code,
                   len(body or b""), started, source=source, run_id=run_id,
                   node_id=node_id)
            raise
        if _lan:
            base = _lan
    url = base.rstrip("/") + norm

    obo_token, obo_mint_claims = (None, {})
    if obo_request is not None:
        # BUILD-OBO-MINT-IN-STACK-CALL-1129 (design sections 1,2,3): the OBO
        # delegation header is written LAST, after the merge of the filtered
        # inbound headers and the mesh-relay claim pair. Two reasons it is not
        # folded into _forward_headers: (a) `extra_headers` is merged with **
        # AFTER the filtered dict, so a key collision there would win over
        # MOD's value (mesh_relay.claim_headers uses X-Mod-Relay-* keys —
        # confirmed, no collision — but the ordering makes that irrelevant
        # either way); (b) the header must be the only authority MOD holds.
        # The inbound denylist is NOT loosened: `_REQ_X_DENY_PREFIX` already
        # drops every `x-mod-*` and `x-on-behalf-of*` copy the caller sent
        # (case-insensitively, so X-MOD-On-Behalf-Of / x-mod-on-behalf-of /
        # X-On-Behalf-Of-User are all stripped before this line), so a stack
        # can never forge the delegation.
        obo_token, obo_mint_claims = _obo_for_call(
            db, obo_request, user, stack, service, method, norm, body)
    elif obo_from_run_user:
        # BUILD-DOROTHY6-PLATFORM-IDENTITY-113 — the NODE path. Same header,
        # written in the SAME position (after the filtered inbound headers and
        # the relay claim pair), but minted from the RUN's user row instead of
        # an inbound caller token. The node's inbound headers are only the
        # Content-Type it validated itself, and `_REQ_X_DENY_PREFIX` still drops
        # every `x-mod-*` / `x-on-behalf-of*` copy, so the delegation cannot be
        # forged from a node config either.
        obo_token, obo_mint_claims = _obo_for_run_user(
            db, user, stack, service, method, norm, body)
    hdrs = {**_forward_headers(inbound_headers, token), **extra_headers}
    if model_key:
        hdrs["Authorization"] = "Bearer " + model_key
        if token:
            hdrs["X-MOD-Route-Token"] = token
    if obo_token:
        hdrs["X-MOD-On-Behalf-Of"] = obo_token

    client = (client_factory or _client_factory)()
    try:
        upstream_req = client.build_request(
            method, url,
            params=query_pairs,
            headers=hdrs, content=body or None)
        resp = await client.send(upstream_req, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        logger.warning("stack_call: upstream unreachable stack=%s svc=%s: %s",
                       stack_id, service, type(exc).__name__)
        _audit(db, user, stack_id, service, method, norm, 502,
               len(body or b""), started, caller_jti=caller_jti,
               obo_jti=(obo_mint_claims or {}).get("jti"), source=source,
               run_id=run_id, node_id=node_id)
        raise HTTPException(status_code=502, detail="Stack service unreachable")

    _audit(db, user, stack_id, service, method, norm, resp.status_code,
           len(body or b""), started, caller_jti=caller_jti,
           obo_jti=(obo_mint_claims or {}).get("jti"), source=source,
           run_id=run_id, node_id=node_id)

    if not max_response_bytes:
        return stack, base, resp, caller_jti, obo_mint_claims, client

    # Buffered variant (the node): the SAME caps, no streaming. Over-cap or an
    # upstream that dies mid-body are node failures, never a silent truncation.
    try:
        raw = b""
        deadline = time.monotonic() + (max_stream_s or MAX_STREAM_S)
        async for chunk in resp.aiter_bytes():
            raw += chunk
            if len(raw) > max_response_bytes:
                logger.warning(
                    "stack_call: response over cap stack=%s svc=%s got=%s",
                    stack_id, service, len(raw))
                await resp.aclose()
                await client.aclose()
                raise HTTPException(status_code=502,
                                    detail="upstream response too large")
            if time.monotonic() > deadline:
                logger.warning(
                    "stack_call: response deadline hit stack=%s svc=%s sent=%s",
                    stack_id, service, len(raw))
                await resp.aclose()
                await client.aclose()
                raise HTTPException(status_code=502, detail="upstream_aborted")
        if recorder is not None:  # buffered node reply: complete, record now
            try:
                recorder.response_started(
                    resp.status_code, resp.headers.get("content-type") or "")
                recorder.tee(raw)
                recorder.finish("complete", db=db)
            except Exception:  # noqa: BLE001
                pass
        return stack, base, {"status": resp.status_code,
                    "headers": _response_headers(resp),
                    "body": raw}, caller_jti, obo_mint_claims, None
    except httpx.HTTPError as exc:
        await resp.aclose()
        await client.aclose()
        logger.warning(
            "stack_call: upstream aborted stack=%s svc=%s reason=%s",
            stack_id, service, type(exc).__name__)
        raise HTTPException(status_code=502, detail="upstream_aborted") from exc
