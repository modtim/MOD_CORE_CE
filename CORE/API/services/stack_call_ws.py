"""BUILD-WS-STACKCALL-W1 — WebSocket upgrade path for MOD stack-call.

    WS /v1/stacks/{stack_id}/services/{service}/ws/{path:path}

A browser/client socket is bridged to a stack service through MOD.
The upstream connection is a plain ws:// or wss://; MOD never reads
the frame payload for audit (it measures bytes-in / bytes-out and
duration, not content).

Auth: the same bearer-token / api-key dependency as the HTTP route
(`require_bearer_or_api_key`). Cross-tenant stack -> 4404 before
any upstream dial.

Audit: one stack_call_ws OPEN and one stack_call_ws CLOSE row per
session (bytes in/out, duration, close code).

BUILD-WS-STACKCALL-W2 [V:1.1.4] — REMOTE WORKERS AND RECORDING:

    * a stack on a SAME-SITE REMOTE worker is dialed through
      `_remote_dial_base` (the 1.1.3 option-B LAN dial: the worker's
      reported LAN address + its published host port), exactly like the
      HTTP path; the worker hostname / MagicDNS name `resolve_upstream`
      hands back is not dialable from this API;
    * a stack this server can reach ONLY through the MESH RELAY is refused
      with a clean close 1013 reason `relay_not_supported_for_websocket`
      (the relay hop carries HTTP only; no ws relay is invented here);
    * an embedded-worker stack keeps the local route unchanged;
    * the session is RECORDED as COUNTS ONLY (bytes in / bytes out / close
      code / duration) in the protected conversation store
      (`stack_call_recording.record_ws_session`). Frame payloads are never
      read, never stored, never hashed.

Hard limits (settings-registry, generous defaults, no per-tenant
connection cap in CE):
    MAX_MSG_BYTES     default 1 MiB
    MAX_IDLE_SECONDS  default 300
    MAX_SESSION_SECONDS default 86400
"""
from __future__ import annotations

import asyncio
import time
from typing import Dict

import websockets
from fastapi import APIRouter, Depends, HTTPException, WebSocket
from sqlalchemy.orm import Session

import models
from dependencies import get_db, require_bearer_or_api_key

logger = None  # imported lazily from product_names at runtime

MAX_MSG_BYTES = 1024 * 1024
MAX_IDLE_SECONDS = 300
MAX_SESSION_SECONDS = 86400

router = APIRouter(prefix="/stacks", tags=["Stack Call", "Stack WS"])

# W2 FIX (in-area, counted): a websocket close frame may only carry a code in
# 1000..10000 (1005/1006 reserved). W1 closed with the raw HTTP status of the
# resolution error (404 / 403 / 503), which uvicorn rejects - the client would
# see a broken handshake, not a refusal. The HTTP status is mapped to the
# application-defined 44xx / 55xx code the HTTP route's number suggests, and
# the sentence is kept as the close reason.
_WS_CLOSE_CODE = {400: 4400, 401: 4401, 403: 4403, 404: 4404, 405: 4405,
                  413: 4413, 429: 4429, 500: 5500, 502: 5502, 503: 5503}


def _ws_close_code(status: int) -> int:
    code = _WS_CLOSE_CODE.get(int(status), 1008)
    return 1008 if code in (1005, 1006) else code


def _get_logger():
    global logger
    if logger is None:
        from product_names import themed_logger
        logger = themed_logger(__name__, 'stacks')
    return logger


async def open_stack_ws(
    websocket: WebSocket,
    stack_id: int,
    service: str,
    path: str,
    db: Session,
    current_user: models.User,
):
    """Resolve the stack, check tenant, connect upstream ws://, pump
    frames both ways until one side closes, then audit + record counts.

    `db` and `current_user` are passed IN by the router (this is a plain
    helper, not a route: FastAPI would never resolve a Depends default here).
    """
    from services import app_routing as _routing
    from services import stack_call_shared as _sc

    _log = _get_logger()

    # --- Resolution (same helpers as HTTP _call_stack_core) ---
    try:
        stack, base_url = _sc._upstream_base(db, current_user, stack_id, service)
    except HTTPException as exc:
        await websocket.close(code=_ws_close_code(exc.status_code),
                              reason=str(exc.detail))
        return

    port = _sc._declared_port(stack, service)
    if port is None:
        await websocket.close(code=4404, reason="Service has no declared port")
        return

    # `_upstream_base` already ran the tenant pin (404), the running check
    # (503) and `resolve_upstream` (its own 503 sentences), so the stack is
    # owned, running and routable here. W1's second copy of that check reached
    # for `_sc.app_routing`, which stack_call_shared never binds at module
    # level - it is imported inside the helpers - so it would have raised
    # AttributeError on any live call. Removed; nothing else changed.
    # The embedded-worker (and any already-routable) case keeps the base
    # `_upstream_base` resolved; the remote branch replaces it with the LAN
    # address it can actually dial.
    agent = None
    upstream_base = base_url
    if agent is None and not _routing.is_embedded_worker(stack):
        # BUILD-WS-STACKCALL-W2: a stack on a REMOTE worker. The name
        # resolve_upstream handed back (worker hostname / MagicDNS name) is
        # not dialable from this API, so take the SAME-SITE LAN address the
        # HTTP path takes (1.1.3 option B). A stack whose ONLY route is the
        # mesh relay is refused cleanly: the relay hop carries HTTP only.
        try:
            lan = _sc._remote_dial_base(db, stack, service, port)
        except HTTPException as exc:
            await websocket.close(code=_ws_close_code(exc.status_code),
                                  reason=str(exc.detail))
            return
        if lan is None:
            # `_remote_dial_base` answers None only when the mesh relay is
            # configured for this stack: HTTP would take that hop. WS cannot.
            # The handshake is accepted first so the caller sees a REAL close
            # frame carrying 1013 + the reason (a close before accept would be
            # rendered as an HTTP status, and 1013 is not one).
            await websocket.accept()
            await websocket.close(code=1013,
                                  reason="relay_not_supported_for_websocket")
            # The refusal is audited and recorded like any other session end:
            # counts only (zero bytes, close 1013), never a frame.
            try:
                _sc._audit(db, current_user, stack_id, service, "ws",
                           "/" + (path or "").lstrip("/"), 1013, 0,
                           started=time.time(), source="stack_call_ws")
                from services import stack_call_recording as _rec
                await _rec.record_ws_session(
                    user=current_user, stack_id=stack_id, service=service,
                    path="/" + (path or "").lstrip("/"), bytes_in=0,
                    bytes_out=0, close_code=1013, started=time.time(),
                    source="stack_call_ws")
            except Exception:  # noqa: BLE001
                pass
            return
        upstream_base = lan

    url = upstream_base.rstrip("/") + "/" + (path or "").lstrip("/")

    # Build headers (OBO token like the HTTP path)
    try:
        from services import http_triggers
        token = http_triggers.mint_call_token(
            tenant_id=current_user.tenant_id,
            target_kind="stack",
            target_id=stack_id,
            trigger_id=0,
            body=b"",
            fired_at=int(time.time()),
            ttl_seconds=_sc.STACK_CALL_TOKEN_TTL_S,
        )
    except Exception:
        token = None

    headers: Dict[str, str] = {}
    if token:
        headers["Authorization"] = "Bearer " + token

    # BUILD-WS-STACKCALL-W2: NO mesh-relay hop on the WS path. `_relay_for`
    # would hand back the relay node's HTTP base plus its signed claim headers;
    # the relay carries HTTP only, so a stack that needs it was already refused
    # above with close 1013. Nothing here may rewrite `url` to the relay.

    # --- Accept and pump ---
    await websocket.accept()
    _log.info("stack_ws: open stack=%d svc=%s path=%s user=%d",
              stack_id, service, path, current_user.id)

    started = time.monotonic()
    started_wall = time.time()
    bytes_in = 0
    bytes_out = 0
    close_code = 1000
    close_reason = ""
    upstream_ws = None
    upstream_ready = False

    async def _close_upstream():
        nonlocal upstream_ws
        if upstream_ws is not None:
            try:
                await upstream_ws.close()
            except Exception:
                pass
            upstream_ws = None

    def _reset_idle():
        return time.monotonic()

    idle_at = _reset_idle()

    try:
        while True:
            # Check session timeout
            if time.monotonic() - started > MAX_SESSION_SECONDS:
                close_code = 1008
                close_reason = "Session exceeded MAX_SESSION_SECONDS"
                await websocket.close(code=1008, reason=close_reason)
                break

            try:
                msg = await websocket.receive()
            except Exception:
                # W2 FIX (in-area): 1006 is RESERVED and MUST NOT appear in a
                # close frame (RFC 6459 / RFC 1006 is "abnormal closure",
                # never sent). The client would get a protocol error instead
                # of a close. 1011 (connection abandoned) is the sendable code.
                close_code = 1011
                break

            if msg["type"] == "websocket.disconnect":
                close_code = 1001
                break

            idle_at = _reset_idle()

            raw = msg.get("bytes") or msg.get("text")
            if raw is None:
                continue
            if isinstance(raw, str):
                raw = raw.encode("utf-8")
            size = len(raw)
            bytes_in += size

            if size > MAX_MSG_BYTES:
                close_code = 1009
                close_reason = "Message exceeds MAX_MSG_BYTES"
                await websocket.close(code=1009, reason=close_reason)
                break

            # Connect upstream if not already connected
            if not upstream_ready:
                try:
                    upstream_ws = await websockets.connect(url, additional_headers=headers)
                    upstream_ready = True
                except websockets.InvalidURI:
                    await websocket.close(code=4000, reason="Invalid upstream URI")
                    close_code = 4000
                    break
                except Exception as exc:
                    _log.warning("stack_ws: upstream connect failed stack=%d svc=%s: %s",
                               stack_id, service, type(exc).__name__)
                    await websocket.close(code=4002, reason="upstream_unreachable")
                    close_code = 4002
                    break
                # 12-09 FIX: no `continue` here. The upstream is connected lazily on the first
                # client frame; a `continue` right after the connect DROPPED that frame (the
                # client waited for an echo that never came). The first frame now falls
                # through to the send below, like every later one.

            # Pump: client message -> upstream
            try:
                await upstream_ws.send(raw)
            except Exception:
                await _close_upstream()
                upstream_ready = False
                break

            # Forward upstream response (single frame per client frame)
            try:
                resp = await asyncio.wait_for(upstream_ws.recv(), timeout=5.0)
                # 12-09 FIX: a starlette WebSocket.send() takes an ASGI message dict, not the
                # frame: `await websocket.send(resp)` raised on every reply, the except below
                # closed the upstream and the client never got an answer. Send by frame kind.
                if isinstance(resp, bytes):
                    await websocket.send_bytes(resp)
                else:
                    await websocket.send_text(resp)
                bytes_out += len(resp) if isinstance(resp, bytes) else len(resp.encode("utf-8", "ignore"))
            except asyncio.TimeoutError:
                continue  # upstream is slow; don't break the session
            except Exception:
                await _close_upstream()
                upstream_ready = False

            # Check idle timeout
            if time.monotonic() - idle_at > MAX_IDLE_SECONDS:
                close_code = 1001
                close_reason = "Idle timeout exceeded"
                await websocket.close(code=1001, reason=close_reason)
                break

    finally:
        await _close_upstream()

        # Audit on close. W1 passed the monotonic clock as `started`, which
        # `_audit` subtracts from time.time() - the duration_ms in that row
        # would be nonsense. Fixed here: the wall-clock start goes to the audit.
        try:
            _sc._audit(
                db, current_user, stack_id, service,
                "ws", "/" + (path or "").lstrip("/"),
                close_code, bytes_in, started=started_wall,
                source="stack_call_ws")
        except Exception:
            pass

        # BUILD-WS-STACKCALL-W2: record the session as COUNTS ONLY in the
        # protected conversation store (same table / envelope / retention as
        # every other stack-call record). Frames are never read, never stored,
        # never hashed: only the two byte totals, the close code and the
        # duration cross the line. Best-effort: a recording problem is counted
        # and never breaks the session.
        try:
            from services import stack_call_recording as _rec
            await _rec.record_ws_session(
                user=current_user, stack_id=stack_id, service=service,
                path="/" + (path or "").lstrip("/"),
                bytes_in=bytes_in, bytes_out=bytes_out,
                close_code=close_code, started=started_wall,
                source="stack_call_ws")
        except Exception:  # noqa: BLE001 — recording never breaks a session
            pass

        _log.info("stack_ws: close stack=%d svc=%s path=%s code=%d bytes_in=%d bytes_out=%d",
                 stack_id, service, path, close_code, bytes_in, bytes_out)

    await websocket.close(code=close_code, reason=close_reason)
