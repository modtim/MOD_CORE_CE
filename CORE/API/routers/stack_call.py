"""2400GX-n6 (launch-completion-megaplan 30.4.5) — generic through-MOD stack call.

    GET|POST|PUT|PATCH|DELETE /v1/stacks/{stack_id}/services/{service}/call/{path:path}

Owner (10-26): end users call stacks THROUGH MOD, not over it. Any HTTP service
of a stack the caller's tenant owns is reachable with a user token or app key;
the response is streamed back. The basic proxy is CE; metering/quotas/queueing
are a later Paid layer.

BUILD-STACK-CALL-NODE-1129: the reusable pieces (tenant pin + upstream resolve,
the declared port, the mesh relay, the caller-token mint, the audit row) now live
in ONE shared module, services/stack_call_shared.py, so the "Stack Service Call"
workflow node and this route share a single resolver, tenant pin and audit
posture. This file keeps what is route-only: the request body read, the path
normalisation, the header filtering and the STREAMING response. The constants are
re-exported here (and passed into the shared call) so a test that patches
`stack_call.MAX_BODY_BYTES` / `MAX_STREAM_S` / `_client_factory` still hits the
value the route actually uses. NO behaviour change.

Reused seams (no second resolver/signer):
  * auth                  dependencies.require_bearer_or_api_key
  * tenant pin + read     services.persistent_stacks_shared_service.get_owned_stack
                          (the exact stack fetch every persistent_stacks route
                          uses: cross-tenant id -> 404, never 403)
  * upstream resolution   services.app_routing.resolve_upstream (stack-service)
  * caller identity       services.http_triggers.mint_call_token (GX.S7)

App keys are NOT allow-listed here (30.4.6 follows 2400GX-n2): they hit the
default-deny until that rule lands.
"""
from __future__ import annotations

import asyncio
import time
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket
from starlette.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

import models
from dependencies import get_db, require_bearer_or_api_key

from services import stack_call_recording, stack_call_shared

from product_names import themed_logger

# FIX-NODE-SHARD6-1129: the route keeps its OWN themed logger exactly as before
# the refactor (tests/test_oz_g4_P5_stacks_themed_logger_ast.py AST-guards that
# every changed file under this subject declares a themed_logger call with the
# 'stacks' key; delegating to the shared module's logger left this file with
# none). The shared core keeps its own logger for its own lines.
logger = themed_logger(__name__, 'stacks')

router = APIRouter(prefix="/stacks", tags=["Stack Call"])

# ---------------------------------------------------------------------------
# WS upgrade path: /{stack_id}/services/{service}/ws/{path:path}
# (BUILD-WS-STACKCALL-W1-CORE-UPGRADE-PATH)
# ---------------------------------------------------------------------------
from services import stack_call_ws as _wss

# Re-exported so existing tests that patch these names on the router still hit
# the value the route reads (they are forwarded into the shared call below).
MAX_BODY_BYTES = stack_call_shared.MAX_BODY_BYTES
CONNECT_TIMEOUT_S = stack_call_shared.CONNECT_TIMEOUT_S
READ_TIMEOUT_S = stack_call_shared.READ_TIMEOUT_S
MAX_STREAM_S = stack_call_shared.MAX_STREAM_S
STACK_CALL_TOKEN_TTL_S = stack_call_shared.STACK_CALL_TOKEN_TTL_S


def _client_factory() -> httpx.AsyncClient:
    """Seam for tests. No redirect following (a 3xx is passed to the caller)."""
    return stack_call_shared._client_factory()


# Re-exported so the existing caller-identity tests (which read/patch these
# names on THIS module) keep working after the move to the shared core.
_caller_claims = stack_call_shared._caller_claims
_obo_for_call = stack_call_shared._obo_for_call
_audit = stack_call_shared._audit
_token_jti = stack_call_shared._token_jti
_normalize_path = stack_call_shared._normalize_path
_upstream_base = stack_call_shared._upstream_base
_relay_for = stack_call_shared._relay_for
_forward_headers = stack_call_shared._forward_headers
_response_headers = stack_call_shared._response_headers
_declared_port = stack_call_shared._declared_port


def _identity_claim_enabled(db: Session) -> bool:
    """Seam for tests (the existing caller-identity tests patch THIS name): the
    platform switch lives in the shared core, one hop away."""
    return stack_call_shared._identity_claim_enabled(db)


@router.api_route(
    "/{stack_id}/services/{service}/call/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    summary="Call an HTTP service of a stack through MOD (streamed)",
)
async def stack_call(
    stack_id: int,
    service: str,
    path: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_bearer_or_api_key),
):
    started = time.time()
    method = request.method.upper()
    raw = request.scope.get("raw_path", b"") or b""
    raw_s = raw.decode("latin-1").split("/call/", 1)[-1] if b"/call/" in raw else ""
    norm = stack_call_shared._normalize_path(path, raw_s)
    # BUILD-STACKCALL-BODY-RECORDING-113: one recorder per call (never raises).
    rec = None
    try:
        rec = stack_call_recording.StackCallRecorder(
            user=current_user, stack_id=stack_id, service=service,
            method=method, path=norm, request=request,
            has_query=bool(request.query_params), started=started)
        rec.resolve_cap(db)
    except Exception:  # noqa: BLE001 — recording never blocks a call
        rec = None
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        if rec is not None:
            rec.reject(413, db=db, declared_bytes=int(declared))
        raise HTTPException(status_code=413, detail="Request body too large")
    parts, size = [], 0
    async for part in request.stream():  # cap while reading (chunked uploads have no length)
        size += len(part)
        if size > MAX_BODY_BYTES:
            if rec is not None:
                rec.reject(413, db=db, declared_bytes=size)
            raise HTTPException(status_code=413, detail="Request body too large")
        parts.append(part)
    body = b"".join(parts)
    if rec is not None:
        rec.set_request_body(body)

    try:
        stack, base, resp, _caller_jti, _obo_claims, client = await stack_call_shared.call_stack(
            db=db, user=current_user, stack_id=stack_id, service=service,
            method=method, path=path, raw_path=raw_s, body=body,
            query=request.query_params,
            inbound_headers=request, started=started, obo_request=request,
            max_response_bytes=0,
            identity_claim_enabled=_identity_claim_enabled,
            client_factory=_client_factory, max_body_bytes=MAX_BODY_BYTES,
            max_stream_s=MAX_STREAM_S, recorder=rec,
        )
    # The 503 audit (stack not running / no routable endpoint) is written by
    # the shared core with the SAME details the route used to write here.
    except HTTPException:
        raise

    async def _close() -> None:
        await resp.aclose()
        await client.aclose()

    # FIX-STACK-CALL-SILENT-200: upstream framing facts read BEFORE the response
    # is committed. `expected` is only trusted for an identity (not
    # content-encoded), non-chunked, non-SSE upstream: a compressed Content-Length
    # is the COMPRESSED size (aiter_bytes() decodes) and a chunked upstream has no
    # total length at all, so neither may be forwarded or checked.
    up_declared = resp.headers.get("content-length") or ""
    up_te = (resp.headers.get("transfer-encoding") or "").lower()
    up_ct = (resp.headers.get("content-type") or "").lower()
    sse = "text/event-stream" in up_ct
    if rec is not None:
        rec.response_started(resp.status_code, up_ct)
    identity = "content-encoding" not in resp.headers
    expected = (int(up_declared) if up_declared.isdigit() and not sse
                and "chunked" not in up_te and identity else None)

    if sse:
        # SSE path: EXACTLY as before (no pre-read, no Content-Length, no
        # short-body check) - an event stream is incremental by design.
        async def _gen_sse():
            deadline = time.monotonic() + MAX_STREAM_S
            outcome = "complete"
            try:
                async for chunk in resp.aiter_bytes():
                    if rec is not None:
                        rec.tee(chunk)  # bounded prefix only; never buffers
                    yield chunk
                    if time.monotonic() > deadline:
                        break
            except (asyncio.CancelledError, GeneratorExit):
                outcome = "cancelled"  # client went away mid-stream
                raise
            except Exception:
                outcome = "failed"
                raise
            finally:
                await _close()
                if rec is not None:
                    await rec.finish_awaited(outcome)

        return StreamingResponse(_gen_sse(), status_code=resp.status_code,
                                 headers=stack_call_shared._response_headers(resp),
                                 background=BackgroundTask(_close))

    # Read the FIRST chunk before committing the 200 + headers: an upstream that
    # dies before a single byte (or ends short of a declared Content-Length
    # without sending anything) gets a clean 502 JSON error instead of a silent
    # empty 200. Healthy streams are unchanged (the chunk is yielded right away).
    stream = resp.aiter_bytes()
    first_chunk: Optional[bytes] = None
    try:
        first_chunk = await stream.__anext__()
    except StopAsyncIteration:
        first_chunk = None
    except httpx.HTTPError as exc:
        await _close()
        logger.warning(
            "stack_call: upstream aborted before first byte route=%s stack=%s "
            "svc=%s sent=0 reason=%s",
            norm[:200], stack.id, service, type(exc).__name__)
        if rec is not None:
            rec.finish("failed", db=db)
        raise HTTPException(status_code=502, detail="upstream_aborted")
    if first_chunk is None and expected:
        await _close()
        logger.warning(
            "stack_call: upstream sent nothing vs declared length route=%s "
            "stack=%s svc=%s sent=0 expected=%s reason=short_of_declared_length",
            norm[:200], stack.id, service, expected)
        if rec is not None:
            rec.finish("failed", db=db)
        raise HTTPException(status_code=502, detail="upstream_aborted")

    out_headers = stack_call_shared._response_headers(resp)
    if expected is not None:
        # forward the upstream Content-Length so a short body is detectable
        out_headers["Content-Length"] = str(expected)

    sent = 0

    async def _gen():
        # decoded bytes (Content-Encoding is dropped); max-duration cap; close on exit
        nonlocal sent
        deadline = time.monotonic() + MAX_STREAM_S
        outcome = "complete"
        try:
            if first_chunk is not None:
                sent += len(first_chunk)
                if rec is not None:
                    rec.tee(first_chunk)
                yield first_chunk
            if time.monotonic() <= deadline:
                async for chunk in stream:
                    sent += len(chunk)
                    if rec is not None:
                        rec.tee(chunk)  # bounded prefix only; never buffers
                    yield chunk
                    if time.monotonic() > deadline:
                        break
            if expected is not None and sent != expected:
                # upstream ended short of (or past) its declared Content-Length:
                # NOT a clean end - abort the response abnormally below
                raise httpx.RemoteProtocolError(
                    "upstream ended short of declared Content-Length")
        except httpx.HTTPError as exc:
            # the upstream died mid-body: re-raise INSIDE the generator so the
            # ASGI server closes the connection without a clean chunked
            # terminator - the client sees a transport error, never a clean
            # (short) 200.
            logger.warning(
                "stack_call: upstream aborted mid-body route=%s stack=%s svc=%s "
                "sent=%s reason=%s",
                norm[:200], stack.id, service, sent, type(exc).__name__)
            outcome = "failed"
            raise
        except (asyncio.CancelledError, GeneratorExit):
            outcome = "cancelled"  # client went away mid-stream
            raise
        finally:
            await _close()
            if rec is not None:
                await rec.finish_awaited(outcome)

    return StreamingResponse(_gen(), status_code=resp.status_code,
                             headers=out_headers,
                             background=BackgroundTask(_close))


# BUILD-WS-STACKCALL-W1 — the WS upgrade route (reuses resolution/authz of the
# shared core; no new network edge, same OBO token path).
#
# 12-08 FIX (found by the b2 L3b integration test): this route used to live on `router`
# with `Depends(require_bearer_or_api_key)`, and `router` is mounted in main.py behind the
# router-level `_tenant_lifecycle_gate`. Both dependency chains need an HTTP `Request`
# (they pull in the OAuth2 bearer scheme), which a WebSocket scope does not have, so EVERY
# upgrade failed with HTTP 500 (`OAuth2AuthorizationCodeBearer.__call__() missing 1
# required positional argument: request`). The unit tests mocked the dependency, so it
# was never seen. The route now lives on its OWN router (`ws_router`, mounted in main.py
# WITHOUT the router-level gate) and does the same two checks itself, the way the TCP
# tunnel does: the principal through `require_bearer_or_api_key` called with an HTTP
# Request view of the websocket scope, and the tenant-lifecycle rule (a WS carries writes,
# so the `writable` rule: a read_only or suspended tenant is refused; a platform admin is
# not gated). Auth failure closes 4401, a locked tenant 4423; every other close code
# (cross-tenant 4404, deny 4403 ...) is unchanged and comes from services.stack_call_ws.
ws_router = APIRouter(prefix="/stacks", tags=["Stack Call"])

WS_CLOSE_UNAUTHENTICATED = 4401
WS_CLOSE_LOCKED = 4423


async def _ws_authenticate(websocket: WebSocket, db: Session) -> models.User:
    """The verified principal for this WebSocket, or an HTTPException."""
    websocket.scope.setdefault("state", {})
    view = Request({**websocket.scope, "type": "http", "method": "GET"})
    return await run_in_threadpool(
        require_bearer_or_api_key,
        authorization=websocket.headers.get("authorization"),
        x_api_key=websocket.headers.get("x-api-key"),
        request=view, db=db)


@ws_router.websocket("/{stack_id}/services/{service}/ws/{path:path}")
async def stack_call_ws(
    websocket: WebSocket,
    stack_id: int,
    service: str,
    path: str,
    db: Session = Depends(get_db),
):
    """Bridge a browser/client socket to a stack service through MOD.

    Auth: the same `require_bearer_or_api_key` as the HTTP route, resolved here (a
    dependency that needs an HTTP Request cannot be solved on a WebSocket route).
    Cross-tenant stack -> 4404 before any upstream dial.

    W2 FIX: the session and the authenticated principal are resolved HERE and
    passed through to `services.stack_call_ws.open_stack_ws` (a plain helper, not a
    route, so FastAPI never resolves Depends there).
    """
    try:
        current_user = await _ws_authenticate(websocket, db)
    except HTTPException:
        await websocket.close(code=WS_CLOSE_UNAUTHENTICATED)
        return
    if not getattr(current_user, "is_platform_admin", False):
        from utils import tenant_lifecycle as _tl
        try:
            _tl._require_writable_for(db, current_user)
        except HTTPException:
            await websocket.close(code=WS_CLOSE_LOCKED)
            return
    await _wss.open_stack_ws(
        websocket, stack_id=stack_id, service=service, path=path,
        db=db, current_user=current_user)
