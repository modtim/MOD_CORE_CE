"""BUILD-STACKCALL-BODY-RECORDING-113 [V:1.1.3] — through-MOD stack calls are recorded.

Owner owner 12-03: "log EVERYTHING" and "Second" (bodies recorded AND protected).
The request and response BODIES of every through-MOD stack call
(`/v1/stacks/{id}/services/{svc}/call/...` and the Stack Service Call workflow
node, both via `services.stack_call_shared.call_stack`) are written into the
protected store `llm_conversations` with `endpoint='stack_call'` — the same
table, the same AES-256-GCM tenant envelope, the same HMAC chain, the same
retention / purge / tombstone logic as a model conversation. No new column: the
existing `endpoint` column is the kind, `model` carries the service name, and
method / path (query dropped) / content types / the two bodies live INSIDE the
sealed request and reply payloads.

What is recorded (write side only):
  * tenant, user (NULL when no end user), app, api_key_id, stack, service,
    method, path, status, latency, request body, response body, truncated flag;
  * a UTF-8 text body is stored as text (best-effort secret scrub applies via
    `conversation_recording`), capped so its stored JSON stays within
    `llm.conversation_max_stored_bytes`; a body over the cap keeps a prefix, the
    full size and the full sha256 and the row says `truncated`;
  * a binary / non-UTF-8 body is stored as size + sha256 + a short base64
    prefix only — never the bytes;
  * a streamed reply is TEED: only a bounded prefix is ever held in memory, the
    stream is not buffered and never delayed; a client disconnect or an upstream
    that dies mid-body is recorded `cancelled` / `failed` with `partial: true`;
  * a refused call (400 / 403 / 404 / 413 / 503) is recorded `rejected` with the
    error class; the requested stack id is stored inside the sealed payload
    only, and the `stack_id` column stays NULL unless the caller's own tenant
    owns the stack, so another tenant's stack is never named.

Recording is best-effort and OFF the hot path: it runs after the response has
completed, in an executor thread with its own session, and a failure is counted
loudly (`conversation_recording.record_failures()`) and never breaks or slows the
proxied call. The stack-call grant observe/enforce behaviour and the
`stack_call` audit row are untouched.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import logging
import threading
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

KIND = "stack_call"

# Refusals: the HTTP status -> the error class stored in the sealed reply.
_REJECT_CLASS = {
    400: "invalid_path", 403: "grant_denied", 404: "not_found",
    413: "request_too_large", 503: "service_unavailable",
}
# A refusal raised before the caller's tenant pin proved ownership must not
# put the requested stack id into the (FK) stack_id column.
_PRE_PIN = (400, 404, 413)
_BINARY_PREFIX_BYTES = 256
_FALLBACK_CAP = 65536
_WAIT_S = 2.0  # how long the response end may wait for the write

# Executor futures still running (tests drain them; production never waits).
_pending: set = set()
_pending_lock = threading.Lock()


def _session_factory():
    """Seam for tests: a fresh session for the off-hot-path write."""
    from database import SessionLocal
    return SessionLocal()


def redact_path(path: Optional[str]) -> str:
    """The call path with any query / fragment dropped (query is redacted)."""
    p = str(path or "")
    for sep in ("?", "#"):
        p = p.split(sep, 1)[0]
    return p[:500]


def _json_size(text: str) -> int:
    return len(json.dumps(text).encode("utf-8"))


def _fit_text(text: str, cap: int) -> str:
    """The longest prefix of `text` whose JSON encoding fits in `cap` bytes."""
    if _json_size(text) <= cap:
        return text
    lo, hi = 0, len(text)
    while lo < hi:  # binary search on characters, cap is in encoded bytes
        mid = (lo + hi + 1) // 2
        if _json_size(text[:mid]) <= cap:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo]


def describe_body(prefix: bytes, total: int, sha256: str, cap: int,
                  content_type: str = "") -> Dict[str, Any]:
    """The storable description of ONE body.

    `prefix` is the first bytes seen (bounded by the caller), `total` the full
    size, `sha256` the hash of the FULL body. Text -> {kind:'text', text, ...};
    anything not UTF-8 text (or holding a NUL) -> {kind:'binary', prefix_b64}.
    """
    cap = max(int(cap or _FALLBACK_CAP), 1024)
    out: Dict[str, Any] = {"bytes": int(total), "sha256": sha256,
                           "content_type": (content_type or "")[:128]}
    if total == 0:
        return {**out, "kind": "empty", "truncated": False}
    cut = prefix[:cap]
    text: Optional[str] = None
    if b"\x00" not in cut:
        for drop in range(0, 4):  # a cut may split a multibyte character
            try:
                text = (cut[:len(cut) - drop] if drop else cut).decode("utf-8")
                break
            except UnicodeDecodeError:
                if len(cut) >= total and drop == 0:
                    break  # a COMPLETE body that is not UTF-8: binary
                continue
    if text is None:
        keep = prefix[:min(cap, _BINARY_PREFIX_BYTES)]
        return {**out, "kind": "binary", "truncated": total > len(keep),
                "prefix_b64": base64.b64encode(keep).decode("ascii")}
    fitted = _fit_text(text, cap)
    truncated = total > len(fitted.encode("utf-8")) or fitted != text
    return {**out, "kind": "text", "text": fitted, "truncated": bool(truncated)}


class BodyTee:
    """Holds a bounded prefix + running size/sha256 of a body that streams by."""

    def __init__(self, keep_bytes: int):
        self._keep = max(int(keep_bytes), 0)
        self._buf = bytearray()
        self._sha = hashlib.sha256()
        self.total = 0

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.total += len(chunk)
        self._sha.update(chunk)
        room = self._keep - len(self._buf)
        if room > 0:
            self._buf += chunk[:room]

    @property
    def prefix(self) -> bytes:
        return bytes(self._buf)

    @property
    def sha256(self) -> str:
        return self._sha.hexdigest()


def drain_pending(timeout: float = 10.0) -> None:
    """Wait for in-flight executor writes (tests; never called on the hot path)."""
    end = time.time() + timeout
    while time.time() < end:
        with _pending_lock:
            live = [f for f in _pending if not f.done()]
        if not live:
            return
        time.sleep(0.01)


# ---------------------------------------------------------------------------
# BUILD-WS-STACKCALL-W2 [V:1.1.4] — the WS session is recorded as COUNTS ONLY.
#
# The same protected store, the same tenant envelope, the same retention /
# purge / tombstone / DSAR logic as every other stack-call record, reached
# through the same `conversation_recording.record_call` writer. What is
# different: a websocket session has no single request/response body, so the
# sealed payload carries ONLY measurements: bytes in, bytes out, the close
# code and the duration. Frame payloads are never read, never stored, never
# hashed, never logged by this module; there is no tee and no prefix here.
# Best-effort like the rest: the write runs on an executor thread with its own
# session and a failure is counted, never raised into the session.
# ---------------------------------------------------------------------------
_WS_CLOSE_CLASS = {
    1000: None, 1001: "session_closed", 1006: "connection_aborted",
    1008: "session_timeout", 1009: "message_too_large",
    1013: "relay_not_supported_for_websocket",
}


async def record_ws_session(*, user, stack_id: int, service: str,
                            path: str, bytes_in: int, bytes_out: int,
                            close_code: int, started: float,
                            source: Optional[str] = None) -> None:
    """ONE sealed conversation row for a finished stack-call WS session.

    Counts only: `bytes_in` / `bytes_out` / `close_code` / duration. The caller
    passes the totals it measured itself; this function never sees a frame.
    """
    code = int(close_code or 1000)
    status = ("success" if code == 1000
              else "cancelled" if code in (1001, 1008) else "failed")
    cls = _WS_CLOSE_CLASS.get(code, "closed_abnormally")
    error = ({"class": cls, "http_status": None, "close_code": code}
             if cls else None)
    body = {"kind": KIND, "service": str(service or ""), "method": "WS",
            "path": redact_path(path), "requested_stack_id": int(stack_id),
            "bytes_in": max(int(bytes_in or 0), 0),
            "bytes_out": max(int(bytes_out or 0), 0),
            "close_code": code}
    if source:
        body["source"] = str(source)
    reply = {"http_status": None, "content_type": "websocket",
             "bytes_in": body["bytes_in"], "bytes_out": body["bytes_out"],
             "close_code": code}
    if error:
        reply["error"] = error

    tenant_id = getattr(user, "tenant_id", None)
    user_id = getattr(user, "id", None)
    if tenant_id is None:
        return
    loop = asyncio.get_running_loop()
    fut = loop.run_in_executor(
        None, lambda: _write_ws_row(tenant_id, user_id, stack_id, body, reply,
                                    status, error, started))
    with _pending_lock:
        _pending.add(fut)
    fut.add_done_callback(lambda f: _pending.discard(f))
    try:
        await asyncio.wait_for(asyncio.shield(fut), _WAIT_S)
    except asyncio.TimeoutError:
        logger.warning("stack_call_recording: ws row still running after %ss",
                       _WAIT_S)
    except Exception as e:  # noqa: BLE001 — recording never breaks a session
        _count_failure(e, f"stack_call_ws tenant={tenant_id}", tenant_id)


def _write_ws_row(tenant_id, user_id, stack_id, body, reply, status, error,
                  started) -> None:
    sess = closer = None
    try:
        sess, closer = _open_seam_session()
        from services import conversation_recording as _cr
        _cr.record_call(
            sess, tenant_id=tenant_id, user_id=user_id, app_id=None,
            api_key_id=None, request_id=None, model=body["service"],
            stack_id=int(stack_id), endpoint=KIND, stream=True, body=body,
            response=reply, usage=None,
            latency_ms=max(int((time.time() - float(started or time.time()))
                               * 1000), 0),
            status=status, error=error)
    except Exception as e:  # noqa: BLE001 — never into the session
        _count_failure(e, f"stack_call_ws tenant={tenant_id}", tenant_id)
    finally:
        try:
            if closer is not None:
                closer()
        except Exception:  # noqa: BLE001
            pass


def _open_seam_session():
    """(session, closer) from the module's own session seam."""
    sess = _session_factory()
    return sess, (sess.close if hasattr(sess, "close") else None)


def _count_failure(err: Exception, where: str, tenant_id) -> None:
    try:
        from services import conversation_recording as _cr
        _cr._note_failure(err, where, tenant_id)
    except Exception:  # noqa: BLE001
        logger.warning("stack_call_recording: ws failure not counted: %s", err)


class StackCallRecorder:
    """One per through-MOD call. Collects, then writes ONE conversation row.

    Every public method is exception-safe: a recording problem is counted
    loudly and is never raised into the proxied call.
    """

    def __init__(self, *, user, stack_id: int, service: str, method: str,
                 path: str, request_body: bytes = b"", request=None,
                 source: Optional[str] = None, run_id: Optional[int] = None,
                 has_query: bool = False, started: Optional[float] = None,
                 cap: int = 0):
        self._lock = threading.Lock()
        self.done = False
        self.tenant_id = getattr(user, "tenant_id", None)
        self.user_id = getattr(user, "id", None)
        self.stack_id = stack_id
        self.service = str(service or "")
        self.method = str(method or "GET").upper()
        self.path = redact_path(path)
        self.has_query = bool(has_query)
        self.source = source
        self.run_id = run_id
        self.started = time.time() if started is None else started
        self.cap = int(cap or _FALLBACK_CAP)
        self.req_raw = bytes(request_body or b"")
        self.req_ct = ""
        self.resp = BodyTee(self.cap)
        self.resp_ct = ""
        self.http_status: Optional[int] = None
        self.request_id: Optional[str] = None
        self.api_key_id: Optional[int] = None
        self.app_id: Optional[int] = None
        self.declared_request_bytes: Optional[int] = None
        self.db_provider = None
        try:  # attribution is read ONLY from what auth already recorded
            if request is not None:
                from utils.request_principal import run_owner_api_key_id
                self.api_key_id = run_owner_api_key_id(request)
                self.request_id = (request.headers.get("x-request-id")
                                   or "").strip() or None
                self.req_ct = (request.headers.get("content-type") or "")[:128]
            from utils.request_principal import get_app_id
            self.app_id = get_app_id()
            if request is not None:  # the app's own DB provider (honours overrides)
                from dependencies import get_db
                self.db_provider = request.app.dependency_overrides.get(
                    get_db, get_db)
        except Exception:  # noqa: BLE001 — attribution never breaks a call
            pass

    # -- collection (hot path: must be cheap and must never raise) ----------
    def resolve_cap(self, db) -> None:
        """Read the tenant's llm.conversation_max_stored_bytes ONCE, before the
        reply starts, so the tee holds exactly the configured prefix (settings
        are cached; a failure keeps the 64 KiB default)."""
        try:
            from services import platform_settings
            cap = int(platform_settings.get_setting(
                "llm.conversation_max_stored_bytes", db, self.tenant_id))
            self.cap = max(cap, 1024)
            if self.resp.total == 0:
                self.resp = BodyTee(self.cap)
        except Exception:  # noqa: BLE001
            pass

    def set_request_body(self, body: bytes) -> None:
        self.req_raw = bytes(body or b"")

    def response_started(self, status: int, content_type: str = "") -> None:
        self.http_status = int(status)
        self.resp_ct = (content_type or "")[:128]

    def tee(self, chunk: bytes) -> None:
        try:
            self.resp.feed(chunk)
        except Exception:  # noqa: BLE001
            pass

    # -- terminal events ----------------------------------------------------
    def reject(self, http_status: int, *, db=None,
               declared_bytes: Optional[int] = None) -> None:
        """A refused/failed call that never produced a reply (sync, caller db)."""
        self.declared_request_bytes = declared_bytes
        cls = ("upstream_unreachable" if http_status == 502
               else _REJECT_CLASS.get(int(http_status), "refused"))
        st = "failed" if http_status == 502 else "rejected"
        self._write(st, error={"class": cls, "http_status": int(http_status)},
                    http_status=int(http_status), db=db)

    def finish(self, outcome: str = "complete", *, db=None) -> None:
        """A call that reached the upstream. outcome: complete | cancelled |
        failed (the reply ended abnormally; both bodies are partial)."""
        status = int(self.http_status or 0)
        if outcome == "cancelled":
            st = "cancelled"
        elif outcome == "failed" or status >= 500:
            st = "failed"
        else:
            st = "success"
        err = ({"class": "client_disconnected" if outcome == "cancelled"
                else "upstream_aborted", "http_status": status}
               if outcome in ("cancelled", "failed") else None)
        self._write(st, error=err, http_status=status, db=db,
                    partial=outcome in ("cancelled", "failed"))

    async def finish_awaited(self, outcome: str = "complete") -> None:
        """Hot-path variant: the write runs on an executor thread with its own
        session. The event loop is never blocked; the response end waits for it
        for at most `_WAIT_S` (a slow write then finishes in the background).
        Never raises (a cancel of the waiter is the only exception passed on)."""
        try:
            loop = asyncio.get_running_loop()
            fut = loop.run_in_executor(None, self._finish_own_session, outcome)
            with _pending_lock:
                _pending.add(fut)
            fut.add_done_callback(lambda f: _pending.discard(f))
            try:
                await asyncio.wait_for(asyncio.shield(fut), _WAIT_S)
            except asyncio.TimeoutError:
                logger.warning("stack_call_recording: write still running "
                               "after %ss; response ended without it", _WAIT_S)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._count(e)

    def _open_session(self):
        """(session, closer): the app's own DB provider (a fresh session in
        production, the test session under a get_db override), else the seam."""
        prov = self.db_provider
        if prov is None:
            sess = _session_factory()
            return sess, (sess.close if hasattr(sess, "close") else None)
        res = prov()
        if inspect.isgenerator(res):
            return next(res), res.close
        return res, None

    def _finish_own_session(self, outcome: str) -> None:
        closer = None
        try:
            sess, closer = self._open_session()
            self.finish(outcome, db=sess)
        except Exception as e:  # noqa: BLE001
            self._count(e)
        finally:
            try:
                if closer is not None:
                    closer()
            except Exception:  # noqa: BLE001
                pass

    # -- the write ----------------------------------------------------------
    def _count(self, err: Exception) -> None:
        try:
            from services import conversation_recording as _cr
            _cr._note_failure(err, f"stack_call tenant={self.tenant_id}",
                              self.tenant_id)
        except Exception:  # noqa: BLE001
            logger.warning("stack_call_recording: failure not counted: %s", err)

    def _write(self, status: str, *, error, http_status: int, db,
               partial: bool = False) -> None:
        with self._lock:
            if self.done:
                return
            self.done = True
        try:
            if self.tenant_id is None or db is None:
                return
            from services import conversation_recording as _cr
            cap = _cr._settings(db, self.tenant_id)["max_stored_bytes"]
            raw = self.req_raw
            req_body = describe_body(raw[:cap], len(raw),
                                     hashlib.sha256(raw).hexdigest(), cap,
                                     self.req_ct)
            if self.declared_request_bytes is not None and not raw:
                req_body = {"kind": "not_read", "truncated": False,
                            "bytes": int(self.declared_request_bytes)}
            reply: Dict[str, Any] = {"http_status": http_status or None,
                                     "content_type": self.resp_ct}
            if self.resp.total or http_status:
                reply["body"] = describe_body(
                    self.resp.prefix, self.resp.total, self.resp.sha256, cap,
                    self.resp_ct)
            if error:
                reply["error"] = error
            if partial:
                reply["partial"] = True
            request = {"kind": KIND, "service": self.service,
                       "method": self.method, "path": self.path,
                       "has_query": self.has_query,
                       "requested_stack_id": self.stack_id,
                       "body": req_body}
            if self.source:
                request["source"] = self.source
                if self.run_id is not None:
                    request["run_id"] = int(self.run_id)
            # A refusal before the tenant pin proved ownership never fills the
            # FK column with an id the caller may not own.
            row_stack = (None if (error and error.get("http_status") in _PRE_PIN)
                         else self.stack_id)
            _cr.record_call(
                db, tenant_id=self.tenant_id, user_id=self.user_id,
                app_id=self.app_id, api_key_id=self.api_key_id,
                request_id=self.request_id, model=self.service,
                stack_id=row_stack, endpoint=KIND, stream=False,
                body=request, response=reply, usage=None,
                latency_ms=int((time.time() - self.started) * 1000),
                status=status, error=error)
        except Exception as e:  # noqa: BLE001 — never into the proxied call
            self._count(e)
