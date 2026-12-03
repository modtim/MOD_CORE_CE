"""BUILD-LLM-CHAT-RECORDING-113 [V:1.1.3] — model-traffic conversation log.

Owner owner 12-02: "all data going through MOD MUST be logged. PERIOD". Every
call on the tenant LLM surface — POST /v1/llm/chat/completions (including
`stream: true`), /v1/llm/embeddings and /v1/llm/rerank — writes ONE row to
`llm_conversations` carrying the request text and the model's reply, attributed
to tenant + user + app + api-key id + stack.

Posture this module owns:

* ALWAYS ON. There is no per-tenant opt-out and no default-off: the retention
  setting (`llm.conversation_retention_days`, 30..2555, default 365) shortens
  the window, it cannot disable the write. `0` is rejected by the validator.
* NEVER breaks the call. Every entry point here swallows its own errors and
  counts the failure loudly (a module-level counter + a WARNING + one
  `conversation_record_failed` audit row per failure storm (>=60 s apart)),
  because
  a lost record is a reporting gap and a failed record must not turn a
  successful model call into an outage — same posture as `_record_usage`.
* SIZE-CAPPED, never silently dropped. Over `llm.conversation_max_stored_bytes`
  (default 64KB) the row keeps a prefix, sets `truncated=true`, and keeps the
  sha256 + byte size of the FULL payload so the record is honest about what it
  dropped.
* NO key material. `api_key_id` is a row id; the read route returns a redacted
  prefix only (never a hash an attacker could crack, never the key).
* Two-step erasure. Retention EXPIRES a row (deleted_at stamped, stored
  prompt/reply text nulled, hashes + metadata kept) and a second window
  (`llm.conversation_purge_after_days`) hard-deletes it; DSAR erase
  (`erase_subject`) hard-deletes by user_id / tenant_id. A legal-hold profile
  can refuse either. Stored text is secret-scrubbed best-effort
  (`llm.conversation_redact_secrets`).
* Image parts are reduced to `{type, detail, bytes, sha256}` — a `data:` URI
  (which can carry an entire document) is never persisted.

Shared code: ships to PAID and CE alike (no manifest deny, no licence gate,
no quantity cap). The privacy/legal hooks (DSAR / legal hold / consent) are
imported through `utils.paid_import.optional_paid` so the CE extract keeps
working when the paid module is absent.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import models

from services import log_protection as lp

logger = logging.getLogger(__name__)

# Failure counter: how many record attempts have failed since process start.
# Surfaced on the tenant read route (`record_failures`) so a silent logging
# break can never hide: the count is the evidence, not a log line nobody reads.
_record_failures = 0
_failures_lock = threading.Lock()
# Stamp of the last `conversation_record_failed` audit row (one row per
# failure storm (>=60 s apart): a hard-broken backend must not flood an
# append-only table).
_last_audit_ts = 0.0


def record_failures() -> int:
    """How many conversation writes have failed in this process."""
    return int(_record_failures)


def _note_failure(err: Exception, context: str,
                  tenant_id: Optional[int] = None) -> None:
    """Count + shout. Never raises: this is the last stop on a best-effort
    write path (the model call already succeeded and must stay successful)."""
    global _record_failures
    with _failures_lock:
        _record_failures += 1
        n = _record_failures
    logger.warning("conversation_recording: record failed (#%d, %s): %s",
                   n, context, err)
    _audit_failure_once(n, context, tenant_id)


def _settings(db, tenant_id: Optional[int]) -> Dict[str, Any]:
    """The recording tunables, read per call (runtime-settable, DB-backed,
    never env). A settings failure falls back to the shipped defaults rather
    than skipping the write."""
    out: Dict[str, Any] = {"max_stored_bytes": 65536, "retention_days": 365,
                           "redact_secrets": True}
    try:
        from services import platform_settings
        out["max_stored_bytes"] = int(platform_settings.get_setting(
            "llm.conversation_max_stored_bytes", db, tenant_id))
        out["retention_days"] = int(platform_settings.get_setting(
            "llm.conversation_retention_days", db, tenant_id))
        out["redact_secrets"] = bool(platform_settings.get_setting(
            "llm.conversation_redact_secrets", db, tenant_id))
    except Exception as e:  # noqa: BLE001 — a settings read never stops a record
        logger.warning("conversation_recording: settings read failed: %s", e)
    return {"max_stored_bytes": max(out["max_stored_bytes"], 1024),
            "retention_days": max(out["retention_days"], 30),
            "redact_secrets": out["redact_secrets"]}


# --- m10: best-effort secret scrub for stored text ---------------------------
# Pattern based, so it can miss secrets; it is a second line of defence behind
# the retention erase, never the only control.
_SECRET_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
                re.S), "[REDACTED PRIVATE KEY]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED AWS KEY]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), "[REDACTED API KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghs|ghu|github_pat|glpat|xox[abp])[-_][A-Za-z0-9_\-]{16,}"),
     "[REDACTED TOKEN]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]{12,}"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|token)"
                r"(\s*[:=]\s*)(\"[^\"\n]{4,}\"|'[^'\n]{4,}'|[^\s\"',;]{4,})"),
     r"\1\2[REDACTED]"),
]


def scrub_secrets(obj: Any) -> Any:
    """Return `obj` with obvious secrets masked in every string (recursing
    through dicts/lists). Best-effort; never raises (on error the input is
    returned unchanged so a record is not lost)."""
    try:
        if isinstance(obj, str):
            out = obj
            for pat, repl in _SECRET_PATTERNS:
                out = pat.sub(repl, out)
            return out
        if isinstance(obj, dict):
            return {k: scrub_secrets(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [scrub_secrets(v) for v in obj]
    except Exception as e:  # noqa: BLE001
        logger.warning("conversation_recording: secret scrub failed: %s", e)
    return obj


def _audit_failure_once(count: int, context: str,
                        tenant_id: Optional[int] = None) -> None:
    """One append-only audit row per failure BURST (>=60 s apart), so a
    silently broken logger is visible in the audit trail and not only in
    the process counter. Never raises: audit failure of a failed record
    must not touch the model call either."""
    global _last_audit_ts
    now = time.monotonic()
    if now - _last_audit_ts < 60:
        return
    _last_audit_ts = now
    try:
        from database import SessionLocal
        audit_db = SessionLocal()
    except Exception as e:  # noqa: BLE001
        logger.warning("conversation_recording: no audit session: %s", e)
        return
    try:
        audit_db.add(models.AuditEvent(
            event_name="conversation_record_failed",
            tenant_id=tenant_id,
            details={"failures_so_far": int(count), "context": context[:200]},
        ))
        audit_db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("conversation_recording: failure audit row failed: %s", e)
        try:
            audit_db.rollback()
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            audit_db.close()
        except Exception:  # noqa: BLE001
            pass


def _sha(payload: Any) -> str:
    try:
        raw = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    except Exception:  # noqa: BLE001
        raw = str(payload).encode("utf-8", "ignore")
    return hashlib.sha256(raw).hexdigest()


def _redact_image_parts(messages: Any) -> Tuple[Any, int]:
    """Replace every `image_url` part with its size + hash.

    A `data:` URI is dropped entirely (it IS the document); an https URL is
    kept, because the URL is already a reference the tenant chose to send.
    """
    dropped = 0
    if not isinstance(messages, list):
        return messages, dropped
    out: List[Any] = []
    for msg in messages:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        msg = dict(msg)
        content = msg.get("content")
        if isinstance(content, list):
            parts: List[Any] = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    img = part.get("image_url") or {}
                    url = img.get("url") or ""
                    if url.startswith("data:"):
                        dropped += 1
                        parts.append({"type": "image_url",
                                      "detail": img.get("detail"),
                                      "bytes": len(url.encode("utf-8", "ignore")),
                                      "sha256": _sha(url)})
                        continue
                    parts.append(part)
                    continue
                parts.append(part)
            msg["content"] = parts
        out.append(msg)
    return out, dropped


def _payload_text(payload: Any) -> str:
    """Canonical JSON of a payload, for the size cap + truncation decision."""
    try:
        return json.dumps(payload, sort_keys=True, default=str)
    except Exception:  # noqa: BLE001
        return str(payload)


def _cap(payload: Any, max_bytes: int) -> Tuple[Any, bool, int]:
    """Return (storable, truncated, full_size_bytes).

    A payload over the cap is stored as a JSON string holding the first
    `max_bytes` BYTES (utf-8, cut on a character boundary) — the row says so
    with `truncated=true` and keeps the full payload's sha256, so nothing is
    silently lost. The cap is in bytes, not characters: multibyte text must
    not be able to store several times the configured limit.
    """
    text = _payload_text(payload)
    raw = text.encode("utf-8")
    size = len(raw)
    if size <= max_bytes:
        return payload, False, size
    cut = raw[:max(int(max_bytes), 0)].decode("utf-8", errors="ignore")
    return {"truncated_text": cut, "full_bytes": size}, True, size


# Column widths from LlmConversation (VARCHAR lengths). An over-long value must
# be CLIPPED, never allowed to make the insert fail and lose the record.
_LEN_REQUEST_ID = 128
_LEN_MODEL = 255
_LEN_FINISH = 16
_LEN_ENDPOINT = 16
_ALLOWED_STATUS = ("success", "failed", "rejected", "cancelled")


def _clip(value: Any, n: int) -> Optional[str]:
    """str(value) clipped to n characters, NUL stripped; None stays None."""
    if value is None:
        return None
    return str(value).replace("\x00", "")[:n]


def strip_nul(obj: Any) -> Any:
    """Recursively remove U+0000 from every string (keys and values).

    Postgres JSONB rejects \\u0000, which used to lose the whole row for a
    prompt or reply that contained a NUL."""
    if isinstance(obj, str):
        return obj.replace("\x00", "") if "\x00" in obj else obj
    if isinstance(obj, dict):
        return {strip_nul(k): strip_nul(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [strip_nul(v) for v in obj]
    return obj


def summarize_request(body: dict, endpoint: str,
                      max_bytes: int) -> Tuple[Any, bool, str, int]:
    """The storable request for one call.

    chat -> the `messages[]` array (image parts reduced); embeddings -> the
    `input` (full text for embeddings is size-capped by the same rule);
    rerank -> the `query` + `documents`. Sampling/vector payloads keep ids +
    counts rather than a wall of floats.
    """
    if endpoint == "stack_call":
        # BUILD-STACKCALL-BODY-RECORDING-113: services.stack_call_recording
        # already bounded the body text to `max_bytes` (stored JSON size), so
        # the generic cap is bypassed; the fingerprint is the FULL body's sha.
        inner = body.get("body") if isinstance(body, dict) else None
        inner = inner if isinstance(inner, dict) else {}
        return (body, bool(inner.get("truncated")),
                inner.get("sha256") or _sha(body), int(inner.get("bytes") or 0))
    if endpoint == "chat":
        payload: Any = body.get("messages") or []
    elif endpoint == "embeddings":
        raw_in = body.get("input")
        if isinstance(raw_in, list) and raw_in and isinstance(raw_in[0], list):
            # token-id sampling: keep the shape, not every integer
            payload = {"kind": "token_ids",
                       "count": len(raw_in),
                       "lengths": [len(x) if isinstance(x, list) else 0
                                   for x in raw_in[:64]]}
        else:
            payload = {"kind": "text", "input": raw_in}
    else:
        payload = {"query": body.get("query"),
                   "document_count": len(body.get("documents") or []),
                   "documents": body.get("documents") or []}
    payload, _dropped = _redact_image_parts(payload)
    storable, truncated, size = _cap(payload, max_bytes)
    return storable, truncated, _sha(payload), size


def summarize_completion(data: Any, endpoint: str,
                         max_bytes: int) -> Tuple[Any, bool, str, int, Optional[str]]:
    """The storable reply + its finish_reason.

    chat -> the choices[] (role/content/finish_reason per choice); a streamed
    call passes the REASSEMBLED text as `data` (already reduced by the caller).
    embeddings -> vector count + dimensions + the first few ids of each vector
    (never the floats); rerank -> the ranked index/score list.
    """
    finish: Optional[str] = None
    if endpoint == "stack_call":
        # see summarize_request: the payload is already bounded + fingerprinted
        inner = data.get("body") if isinstance(data, dict) else None
        inner = inner if isinstance(inner, dict) else {}
        return (data, bool(inner.get("truncated")
                           or (isinstance(data, dict) and data.get("partial"))),
                inner.get("sha256") or _sha(data), int(inner.get("bytes") or 0),
                None)
    if endpoint == "chat" and isinstance(data, dict) and "stream_text" in data:
        # the reassembled stream reply, already shaped by the caller
        payload = data
        finish = data.get("finish_reason") or finish
    elif endpoint == "chat" and isinstance(data, dict):
        choices = data.get("choices") or []
        out = []
        for ch in choices:
            if not isinstance(ch, dict):
                out.append(ch)
                continue
            msg = ch.get("message") or {}
            out.append({"index": ch.get("index", 0),
                        "role": msg.get("role", "assistant"),
                        "content": msg.get("content"),
                        "finish_reason": ch.get("finish_reason")})
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
        payload: Any = out
    elif endpoint == "chat" and isinstance(data, dict) and "stream_text" in data:
        # the reassembled stream reply, already shaped by the caller
        payload = data
        finish = data.get("finish_reason") or finish
    elif endpoint == "embeddings" and isinstance(data, dict):
        rows = data.get("data") or []
        payload = {"vector_count": len(rows),
                   "dimensions": [len(r.get("embedding") or [])
                                  if isinstance(r, dict)
                                  and isinstance(r.get("embedding"), list)
                                  else 0 for r in rows[:16]]}
    elif endpoint == "rerank":
        rows = data if isinstance(data, list) else []
        payload = [{"index": r.get("index"), "relevance_score": r.get(
            "relevance_score")} for r in rows if isinstance(r, dict)]
    else:
        payload = data
    storable, truncated, size = _cap(payload, max_bytes)
    if isinstance(data, dict) and data.get("stream_truncated"):
        # the caller already bounded the live stream buffer (memory cap):
        # the stored reply is a prefix even if it fits max_bytes.
        truncated = True
    return storable, truncated, _sha(payload), size, finish


def _maybe_scrub(payload: Any, cfg: Dict[str, Any]) -> Any:
    return scrub_secrets(payload) if cfg.get("redact_secrets", True) else payload


def record_call(db, *, tenant_id: int, user_id: Optional[int],
                app_id: Optional[int], api_key_id: Optional[int],
                request_id: Optional[str], model: str, stack_id: Optional[int],
                endpoint: str, stream: bool, body: dict,
                response: Any, usage: Optional[Dict[str, Any]],
                latency_ms: int, status: str,
                error: Optional[Dict[str, Any]] = None) -> Optional[int]:
    """Write ONE conversation row. Best-effort: returns the row id, or None.

    NEVER raises and NEVER touches the caller's session's outcome — a failed
    record is counted (`record_failures()`) and shouted about, and the model
    call still returns to the client.

    Values are sanitised BEFORE the insert so recording is not lost to a
    column width or a NUL byte: request_id / model / finish_reason / endpoint
    are clipped to their VARCHAR widths and U+0000 is stripped from the stored
    JSON. If the full insert still fails, the loud counter is bumped AND a
    minimal metadata-only row (no prompt/reply text) is written, so the call
    is never entirely unlogged.

    `error` ({"class": ..., "http_status": ...}) is stored as the completion of
    a call that never produced a reply (rejected before the backend, failed,
    or cancelled), so a reader can tell WHY there is no reply.
    """
    st = status if status in _ALLOWED_STATUS else "failed"
    ident = dict(
        tenant_id=tenant_id, user_id=user_id, app_id=app_id,
        api_key_id=api_key_id, request_id=(_clip(request_id, _LEN_REQUEST_ID) or None),
        model=(_clip(model, _LEN_MODEL) or ""), stack_id=stack_id,
        endpoint=(_clip(endpoint, _LEN_ENDPOINT) or "chat"), stream=bool(stream),
        status=st, latency_ms=max(int(latency_ms or 0), 0),
    )
    pt = ct = 0
    try:
        pt = int((usage or {}).get("prompt_tokens", 0) or 0)
        ct = int((usage or {}).get("completion_tokens", 0) or 0)
    except Exception:  # noqa: BLE001
        pt = ct = 0
    try:
        cfg = _settings(db, tenant_id)
        req_payload, req_trunc, req_sha, req_size = summarize_request(
            body, endpoint, cfg["max_stored_bytes"])
        if response is None:
            comp_payload, comp_trunc, comp_sha, comp_size, finish = (
                ({"error": strip_nul(error)} if error else None),
                False, None, 0, None)
        else:
            comp_payload, comp_trunc, comp_sha, comp_size, finish = (
                summarize_completion(response, endpoint,
                                     cfg["max_stored_bytes"]))
        # BUILD-LOG-PROTECTION-113 (owner Tim 12-03 "Second"): the bodies go
        # to rest ENCRYPTED (tenant DEK, AES-256-GCM envelope) and the row
        # joins the tenant's HMAC tamper chain. The plaintext columns stay NULL
        # for new rows — they exist only for pre-protection rows the lazy
        # backfill encrypts. A key-backend failure falls through to the
        # metadata-only fallback below (counted loudly, never a lost call).
        req_ct = comp_ct = None
        req_nonce = comp_nonce = req_key_id = None
        if req_payload is not None:
            req_ct, req_nonce, req_key_id = lp.seal_payload(
                db, tenant_id, strip_nul(_maybe_scrub(req_payload, cfg)))
        if comp_payload is not None:
            comp_ct, comp_nonce, _comp_key_id = lp.seal_payload(
                db, tenant_id, strip_nul(_maybe_scrub(comp_payload, cfg)))
        if req_payload is not None and req_ct is None:
            raise RuntimeError("log protection: envelope seal failed (request)")
        if comp_payload is not None and comp_ct is None:
            raise RuntimeError("log protection: envelope seal failed (reply)")
        _marking, _data_class = lp.marking_summary(db, tenant_id, user_id)
        row = models.LlmConversation(
            **ident,
            messages=None,
            completion=None,
            messages_ct=req_ct,
            completion_ct=comp_ct,
            body_nonce=req_nonce,
            body_key_version=req_key_id,
            request_sha256=req_sha,
            completion_sha256=comp_sha,
            prompt_tokens=pt,
            completion_tokens=ct,
            finish_reason=_clip(finish, _LEN_FINISH),
            truncated=bool(req_trunc or comp_trunc),
            size_bytes=int(req_size + comp_size),
            marking=_marking,
            data_class=_data_class,
        )
        db.add(row)
        db.flush()  # BIGSERIAL id before the chain hash is computed
        lp.stamp_chain(db, row)
        db.commit()
        return row.id
    except Exception as e:  # noqa: BLE001 — a lost record never fails a call
        _note_failure(e, f"record_call tenant={tenant_id} model={model}",
                      tenant_id)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
    # Fallback: metadata only, so the call is at least on record. The
    # degraded marker + error shape is still sealed (nothing at rest in
    # plaintext) and still joins the tenant's chain, so a degraded row never
    # breaks verify_chain.
    try:
        _deg = {"record_degraded": True,
                **({"error": strip_nul(error)} if error else {})}
        _deg_ct, _deg_nonce, _deg_key = lp.seal_payload(db, tenant_id, _deg)
        if _deg_ct is None:
            # Even the degraded marker could not be sealed (key backend down):
            # write the row with NO body at all rather than one plaintext byte.
            # `truncated=True` + the failure counter are the honest signal.
            _deg_ct = _deg_nonce = _deg_key = None
        row = models.LlmConversation(
            **ident, messages=None, completion=None,
            messages_ct=None, completion_ct=_deg_ct,
            body_nonce=_deg_nonce, body_key_version=_deg_key,
            prompt_tokens=pt, completion_tokens=ct, truncated=True,
        )
        db.add(row)
        db.flush()
        lp.stamp_chain(db, row)
        db.commit()
        return row.id
    except Exception as e2:  # noqa: BLE001
        # Already counted once above (one lost call = one failure); log only.
        logger.warning("conversation_recording: minimal row also failed "
                       "(tenant=%s): %s", tenant_id, e2)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return None


def _legal_hold_blocks(db, tenant_id: int) -> bool:
    """DSAR/legal-hold hook: True when an active hold refuses erasure here.

    `services/legal_hold.py` is PAID-only, so the import is guarded: CE has no
    hold service and therefore no hold, which is the same answer as "no".
    """
    try:
        from utils.paid_import import optional_paid
        lh = optional_paid("services.legal_hold")
        if lh is None:
            return False
        return bool(lh.any_hold_covers_tenant(db, tenant_id))
    except Exception as e:  # noqa: BLE001 — fail OPEN on the READ, hold wins
        logger.warning("conversation_recording: legal-hold probe failed: %s", e)
        return True


_MAX_BATCHES_PER_TICK = 20


def _tenant_window(db, key: str, tenant_id: Optional[int], floor: int) -> int:
    """Per-tenant override of a day-window setting (tenant row > platform
    row > default), floored. Never raises."""
    try:
        from services import platform_settings
        return max(int(platform_settings.get_setting(key, db, tenant_id)), floor)
    except Exception as e:  # noqa: BLE001
        logger.warning("conversation_recording: %s read failed: %s", key, e)
        return max(365 if "retention" in key else 30, floor)


def _held_tenant_ids(db, tenant_ids) -> set:
    """Tenant ids (of `tenant_ids`) under an active legal hold, probed ONCE
    per tenant so held rows are excluded in SQL instead of being re-selected
    every tick."""
    return {t for t in tenant_ids
            if t is not None and _legal_hold_blocks(db, t)}


def _candidate_tenant_ids(db, col_filters) -> list:
    q = db.query(models.LlmConversation.tenant_id).distinct()
    for f in col_filters:
        q = q.filter(f)
    return [r[0] for r in q.all()]  # r5-lock-ok: service-side scan


def expire_older_than(db, *, days: Optional[int] = None,
                      tenant_id: Optional[int] = None,
                      limit: int = 500) -> Dict[str, int]:
    """Expire rows past the retention window, then purge long-expired rows.

    EXPIRE: stamp `deleted_at` AND null out `messages` and `completion` in the
    same UPDATE (the full prompts/replies, which may hold pasted secrets);
    hashes, token counts and the rest of the metadata stay. One audit
    tombstone per call.
    PURGE: rows expired more than `llm.conversation_purge_after_days` ago are
    hard-deleted (the metadata row goes too).

    Held tenant ids (paid legal-hold module, import guarded; CE has none) are
    probed once per tenant and excluded in SQL. Rows are taken in id order in
    batches of `limit` until none are left, bounded per call
    (`_MAX_BATCHES_PER_TICK`). `days=None` resolves each tenant's own
    retention override; an explicit `days` applies to every tenant.
    """
    M = models.LlmConversation
    now = datetime.now(timezone.utc)
    batch = max(int(limit), 1)
    stats = {"expired": 0, "purged": 0, "skipped_held": 0}
    try:
        floor = now - timedelta(days=30)
        cands = _candidate_tenant_ids(db, [
            M.deleted_at.is_(None), M.created_at < floor]
            + ([M.tenant_id == tenant_id] if tenant_id is not None else []))
        held = _held_tenant_ids(db, cands)
        stats["skipped_held"] = len(held)
        for tid in cands:
            if tid in held:
                continue
            d = (max(int(days), 30) if days is not None
                 else _tenant_window(db, "llm.conversation_retention_days",
                                     tid, 30))
            stats["expired"] += _expire_tenant(
                db, tid, now - timedelta(days=d), now, batch)
        pcands = _candidate_tenant_ids(db, [
            M.deleted_at.isnot(None), M.created_at.isnot(None)]
            + ([M.tenant_id == tenant_id] if tenant_id is not None else []))
        pheld = _held_tenant_ids(db, pcands)
        for tid in pcands:
            if tid in pheld:
                continue
            pd = _tenant_window(db, "llm.conversation_purge_after_days", tid, 1)
            stats["purged"] += _purge_tenant(
                db, tid, now - timedelta(days=pd), batch)
    except Exception as e:  # noqa: BLE001
        _note_failure(e, "expire_older_than")
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
    if stats["expired"] or stats["purged"]:
        _audit_tombstone(stats["expired"], tenant_id, stats["purged"])
    return stats


def _tenant_pred(tid):
    M = models.LlmConversation
    return M.tenant_id.is_(None) if tid is None else (M.tenant_id == tid)


def _expire_tenant(db, tid, cutoff, now, batch) -> int:
    M = models.LlmConversation
    total = 0
    for _ in range(_MAX_BATCHES_PER_TICK):
        ids = [r[0] for r in (  # r5-lock-ok: service-side scan
            db.query(M.id).filter(_tenant_pred(tid))
            .filter(M.deleted_at.is_(None)).filter(M.created_at < cutoff)
            .order_by(M.id).limit(batch).all())]
        if not ids:
            break
        db.query(M).filter(M.id.in_(ids)).update(
            {"deleted_at": now, "messages": None, "completion": None,
             # BUILD-LOG-PROTECTION-113: the ENCRYPTED bodies are erased here
             # too (the tombstone keeps metadata + body hashes + the chain
             # link, so verify_chain stays valid across an expiry).
             "messages_ct": None, "completion_ct": None,
             "body_nonce": None},
            synchronize_session=False)
        db.commit()
        total += len(ids)
        if len(ids) < batch:
            break
    return total


def _purge_tenant(db, tid, cutoff, batch) -> int:
    """Second-window purge = TOMBSTONE, not hard delete.

    BUILD-LOG-PROTECTION-113: the tamper chain is keyed by row id, so yanking
    a row out of the table would make a later row's `previous_hash` point at
    nothing and `verify_chain` would cry BREAK on an honest purge. The purge
    therefore keeps the row (metadata + body hashes + chain link) and erases
    every body column. ISO 27001 (no hard delete) points the same way.
    """
    M = models.LlmConversation
    total = 0
    for _ in range(_MAX_BATCHES_PER_TICK):
        ids = [r[0] for r in (  # r5-lock-ok: service-side scan
            db.query(M.id).filter(_tenant_pred(tid))
            .filter(M.deleted_at.isnot(None)).filter(M.deleted_at < cutoff)
            .order_by(M.id).limit(batch).all())]
        if not ids:
            break
        db.query(M).filter(M.id.in_(ids)).update(
            {"messages": None, "completion": None,
             "messages_ct": None, "completion_ct": None,
             "body_nonce": None},
            synchronize_session=False)
        db.commit()
        total += len(ids)
        if len(ids) < batch:
            break
    return total


def erase_subject(db, *, user_id: Optional[int] = None,
                  tenant_id: Optional[int] = None,
                  actor_user_id: Optional[int] = None) -> Dict[str, Any]:
    """DSAR erase: hard-delete every recorded conversation row for a user_id
    and/or a tenant_id. At least one selector is required. A tenant under an
    active legal hold refuses the erasure (`refused_hold`). One audit row
    records the erase (counts and selector only, never content)."""
    if user_id is None and tenant_id is None:
        raise ValueError("erase_subject needs a user_id or a tenant_id")
    M = models.LlmConversation
    q = db.query(M)
    if user_id is not None:
        q = q.filter(M.user_id == user_id)
    if tenant_id is not None:
        q = q.filter(M.tenant_id == tenant_id)
    tenant_set = {r[0] for r in q.with_entities(M.tenant_id).distinct().all()}
    held = _held_tenant_ids(db, tenant_set)
    if held:
        return {"erased": 0, "refused_hold": sorted(held)}
    # BUILD-LOG-PROTECTION-113: a DSAR erase erases the BODIES and stamps
    # deleted_at; the row stays as a tombstone so the tenant's HMAC chain
    # (keyed by id) stays verifiable. The subject's text is gone — which is
    # what DSAR asks for — and the metadata that survives is the same
    # attribution the audit trail already carries.
    n = q.update({"deleted_at": datetime.now(timezone.utc),
                  "messages": None, "completion": None,
                  "messages_ct": None, "completion_ct": None,
                  "body_nonce": None},
                 synchronize_session=False)  # r5-lock-ok: DSAR erase by selector
    db.commit()
    try:
        db.add(models.AuditEvent(
            event_name="llm_conversation_dsar_erase", tenant_id=tenant_id,
            details={"erased": int(n), "user_id": user_id,
                     "tenant_id": tenant_id, "actor_user_id": actor_user_id}))
        db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("conversation_recording: dsar audit failed: %s", e)
        db.rollback()
    return {"erased": int(n), "refused_hold": []}


def _audit_tombstone(count: int, tenant_id: Optional[int] = None,
                     purged: int = 0) -> None:
    """One append-only audit row per call that expired/purged conversations."""
    try:
        from database import SessionLocal
        audit_db = SessionLocal()
    except Exception as e:  # noqa: BLE001
        logger.warning("conversation_recording: no audit session: %s", e)
        return
    try:
        audit_db.add(models.AuditEvent(
            event_name="llm_conversation_retention_expiry",
            tenant_id=tenant_id,
            details={"expired": count, "hard_deleted": purged},
        ))
        audit_db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("conversation_recording: tombstone write failed: %s", e)
        try:
            audit_db.rollback()
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            audit_db.close()
        except Exception:  # noqa: BLE001
            pass


def list_rows(db, *, tenant_id: int, days: int = 30,
              model: Optional[str] = None, user_id: Optional[int] = None,
              limit: int = 50, cursor: Optional[int] = None,
              max_limit: int = 200) -> Tuple[List[models.LlmConversation], Optional[int], int, int]:
    """The tenant-pinned, newest-first, keyset-paged row query shared by the
    metadata view and the body-read path. Returns (rows, next_cursor, days,
    limit). Rows already soft-deleted are not returned."""
    days = max(1, min(int(days), 365))
    limit = max(1, min(int(limit), int(max_limit)))
    since = datetime.now(timezone.utc) - timedelta(days=days)
    q = (db.query(models.LlmConversation)
         .filter(models.LlmConversation.tenant_id == tenant_id)
         .filter(models.LlmConversation.deleted_at.is_(None))
         .filter(models.LlmConversation.created_at >= since))  # r5-lock-ok: service-side scan
    if model:
        q = q.filter(models.LlmConversation.model == model)
    if user_id is not None:
        q = q.filter(models.LlmConversation.user_id == int(user_id))
    if cursor is not None:
        q = q.filter(models.LlmConversation.id < int(cursor))
    rows = (q.order_by(models.LlmConversation.id.desc())
            .limit(limit + 1).all())
    nxt = None
    if len(rows) > limit:
        rows = rows[:limit]
        nxt = rows[-1].id
    return rows, nxt, days, limit


def get_row(db, *, tenant_id: int, conversation_id: int) -> Optional[models.LlmConversation]:
    """One live row by id, pinned to the caller's tenant (None otherwise)."""
    return (db.query(models.LlmConversation)
            .filter(models.LlmConversation.id == int(conversation_id))
            .filter(models.LlmConversation.tenant_id == int(tenant_id))
            .filter(models.LlmConversation.deleted_at.is_(None))
            .first())  # r5-lock-ok: service-side read


def list_conversations(db, *, tenant_id: int, days: int = 30,
                      model: Optional[str] = None,
                      user_id: Optional[int] = None,
                      limit: int = 50, cursor: Optional[int] = None) -> Dict[str, Any]:
    """The tenant-admin METADATA view: newest-first, keyset-paged, tenant-pinned.

    `tenant_id` comes from the CALLER's verified tenant, never from the client,
    so a platform admin cannot reach another tenant's text through this route
    (the cross-tenant read stays a separate, platform-admin-only surface).
    Carries no bodies (see `_row_view`).
    """
    rows, nxt, days, _limit = list_rows(
        db, tenant_id=tenant_id, days=days, model=model, user_id=user_id,
        limit=limit, cursor=cursor)
    return {
        "tenant_id": tenant_id,
        "days": days,
        "count": len(rows),
        "next_cursor": nxt,
        "record_failures": record_failures(),
        "items": [_row_view(r) for r in rows],
    }


def get_one(db, *, tenant_id: int, conversation_id: int) -> Optional[Dict[str, Any]]:
    """One row's METADATA by id, still pinned to the caller's tenant."""
    row = get_row(db, tenant_id=tenant_id, conversation_id=conversation_id)
    return _row_view(row) if row is not None else None


def open_bodies(db, row: models.LlmConversation) -> Tuple[Any, Any, bool]:
    """Decrypt one row's bodies. THE ONLY path that returns plaintext, and
    every caller of it has already passed the read permission checks (slice
    B: `conversation_log:read_bodies` + audit + marking gate).

    Handles the pre-protection legacy shape (plaintext columns) by returning
    them as-is until the lazy backfill encrypts them. Returns
    (messages, completion, ok); ok=False when an envelope cannot be opened
    (key rotated away / foreign tenant) — the reader sees "undecryptable",
    never a crash and never another tenant's text.
    """
    if row.messages_ct is None and row.completion_ct is None:
        if row.messages is None and row.completion is None:
            return None, None, True
        # legacy plaintext row (pre-protection, not yet backfilled)
        return row.messages, row.completion, True
    msgs, ok1 = (lp.open_payload(db, row.tenant_id, row.messages_ct)
                 if row.messages_ct else (None, True))
    comp, ok2 = (lp.open_payload(db, row.tenant_id, row.completion_ct)
                 if row.completion_ct else (None, True))
    return msgs, comp, bool(ok1 and ok2)


def encrypt_existing_rows(db, *, tenant_id: Optional[int] = None,
                          limit: int = 500) -> Dict[str, int]:
    """LAZY backfill: encrypt the plaintext bodies of rows written BEFORE
    BUILD-LOG-PROTECTION-113 and join them to the tenant's chain.

    The migration only ADDs columns (it never reads or rewrites data — a
    migration that touches every row of a live table is its own outage risk);
    this function is the one-off that moves old text into envelopes. It is
    idempotent: a row with NULL plaintext and a non-NULL ct column is already
    done and is skipped. Each row keeps its sha256 fingerprints (the chain
    inputs), so verify_chain can cover backfilled rows too.

    Honest note on the chain: stamping an OLD row gives it a hash it never
    had, so a NEWER row whose previous_hash was written as "" (because its
    predecessor was unstamped at the time) now shows a LINK ANOMALY, not a
    break — exactly the distinction verify_chain already draws.
    """
    M = models.LlmConversation
    stats = {"scanned": 0, "encrypted": 0, "failed": 0}
    q = db.query(M).filter((M.messages.isnot(None)) | (M.completion.isnot(None)))
    if tenant_id is not None:
        q = q.filter(M.tenant_id == int(tenant_id))
    rows = q.order_by(M.id).limit(max(int(limit), 1)).all()  # r5-lock-ok: service-side scan
    for row in rows:
        stats["scanned"] += 1
        try:
            if row.tenant_id is None:
                continue
            if row.messages is not None:
                ct, nonce, key_id = lp.seal_payload(db, row.tenant_id, row.messages)
                if ct is None:
                    raise RuntimeError("seal failed")
                row.messages_ct, row.body_nonce, row.body_key_version = ct, nonce, key_id
                row.messages = None
            if row.completion is not None:
                ct2, _n2, _k2 = lp.seal_payload(db, row.tenant_id, row.completion)
                if ct2 is None:
                    raise RuntimeError("seal failed")
                row.completion_ct = ct2
                row.completion = None
            if not row.integrity_hash:
                lp.stamp_chain(db, row)
            stats["encrypted"] += 1
        except Exception as e:  # noqa: BLE001 — one bad row never stops the sweep
            stats["failed"] += 1
            logger.warning("conversation_recording: backfill row %s failed: %s",
                           row.id, e)
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
    if stats["scanned"]:
        db.commit()
    return stats


def _row_view(row: models.LlmConversation) -> Dict[str, Any]:
    """The tenant-visible shape. Key attribution is REDACTED: the id is not
    echoed as anything usable, and no key material exists in the row anyway.

    BUILD-LOG-PROTECTION-113: the METADATA view carries NO bodies. Bodies are
    returned only by the body-read path (slice B), which requires the
    `conversation_log:read_bodies` capability, a mandatory reason, writes an
    audit row, and passes the marking gate.
    """
    return {
        "id": row.id,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "model": row.model,
        "endpoint": row.endpoint,
        "stream": bool(row.stream),
        "status": row.status,
        "finish_reason": row.finish_reason,
        "prompt_tokens": row.prompt_tokens,
        "completion_tokens": row.completion_tokens,
        "latency_ms": row.latency_ms,
        "size_bytes": row.size_bytes,
        "truncated": bool(row.truncated),
        "request_sha256": row.request_sha256,
        "completion_sha256": row.completion_sha256,
        "request_id": row.request_id,
        "user_id": row.user_id,
        "app_id": row.app_id,
        "api_key": _redact_key(row.api_key_id),
        # NO bodies here: the metadata listing is readable by a tenant admin
        # WITHOUT the body capability. `bodies_encrypted` says whether the
        # row's sealed bodies exist (and are readable only via the body path).
        "bodies_encrypted": bool(row.messages_ct or row.completion_ct
                                 or row.messages or row.completion),
        "chain_ok": bool(row.integrity_hash),
        "marking": row.marking,
        "data_class": row.data_class,
    }


def _redact_key(api_key_id: Optional[int]) -> Optional[str]:
    """Key attribution for a reader: the key's id, never its value.

    The row stores only the id, so there is nothing to leak; the field is kept
    so a tenant can see WHICH of their own keys made the call.
    """
    if api_key_id is None:
        return None
    return f"key:{api_key_id}"
