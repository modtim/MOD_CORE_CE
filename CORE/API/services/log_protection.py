"""BUILD-LOG-PROTECTION-113 [V:1.1.3] — the protected conversation log.

Owner owner 12-03 typed "Second": log EVERYTHING (full bodies) but protect the
conversation log at the SAME level as the data it can contain. This module
owns the two protections that sit at rest on `llm_conversations`:

1. ENCRYPTION AT REST of the body columns. A recorded prompt/reply is sealed
   in an AES-256-GCM envelope keyed by the TENANT's own data key — the same
   per-tenant DEK (`Tenant.encryption_key`) the secrets store uses, wrapped
   by the platform key (`SECRET_ENCRYPTION_KEY` Fernet master, or the Paid
   Vault-transit/PKCS#11/KMIP KEK when `services.key_provider` is present).
   The key itself is NEVER stored in the DB and NEVER logged. Envelope format
   is self-describing:  "aesgcm:v1:<nonce b64>:<ciphertext b64>".
   * Why not reuse `utils.encryption.encrypt_value` (Fernet) directly: the
     brief asks for AES-256-GCM with stored ciphertext + key id + nonce; Fernet
     is AES-128-CBC+HMAC. The KEK path (wrap/unwrap of the tenant DEK) IS
     reused verbatim — that is the repo's FIPS-capable, tenant-scoped path.
   * The sha256 of the plaintext (`request_sha256` / `completion_sha256`)
     stays outside the envelope: it is the integrity fingerprint the tamper
     chain is computed over, and a hash is not the text.
   * Decryption happens ONLY inside the read service, AFTER the permission
     checks (slice B). Nothing in this module hands plaintext to a caller that
     has not passed them.
2. TAMPER EVIDENCE: a per-tenant HMAC-SHA256 chain over the row's METADATA +
   body HASHES (never the plaintext, never the ciphertext), chained to the
   tenant's previous row exactly the way `audit.py` chains
   PermissionAuditLog (CMMC AU-9 / ISO A.8.15). `verify_chain` walks a tenant's
   rows and reports breaks; a retention/DSAR tombstone keeps the chain valid
   (the hash inputs stay; only the bodies are erased).

Key material rules: no key in the DB, no key in logs, no key in errors. A
row whose envelope cannot be opened (key rotated away, foreign tenant) reads
as "undecryptable" — never as a crash and never as another tenant's text.

Shared code: ships to PAID and CE alike. The stronger KEK backends are reached
only through `utils.paid_import.optional_paid` (the CE extract keeps working
on the local Fernet KEK path, same as services/http_triggers.py).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

_ENVELOPE_PREFIX = "aesgcm:v1:"


def _aesgcm():
    """Import AESGCM lazily (cryptography is already a hard dependency of
    utils/encryption.py; a lazy import keeps this module importable in a bare
    process and lets a missing backend surface as a record failure, which
    conversation_recording counts loudly rather than losing the call silently)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return AESGCM


def _key_provider():
    """The KEK backend: Paid services.key_provider when present, else the
    CE-local tenant_key_local path (byte-compatible local wrapping)."""
    from utils.paid_import import optional_paid
    import services.tenant_key_local as _local
    return optional_paid("services.key_provider") or _local


def _chain_key() -> bytes:
    """The HMAC key for the tamper chain: AUDIT_HMAC_KEY (the same key the
    PermissionAuditLog chain uses — one platform integrity key for the audit
    plane), HKDF-derived from SECRET_ENCRYPTION_KEY when it is not configured
    (the CE-safe pattern already shipping in utils/encryption.py's
    _signing_key_bytes). Returns b"" only when neither exists, in which case
    chain columns stay NULL and verify reports 'unverifiable', never 'broken'."""
    key = os.getenv("AUDIT_HMAC_KEY", "")
    if key:
        return key.encode("utf-8")
    master = os.getenv("SECRET_ENCRYPTION_KEY", "")
    if not master:
        return b""
    from cryptography.hazmat.primitives.hashes import SHA256
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return HKDF(algorithm=SHA256(), length=32,
                salt=b"mod-log-chain-salt-v1",
                info=b"mod-log-chain-v1").derive(master.encode("utf-8"))


def tenant_dek(db, tenant_id: int) -> Tuple[bytes, str]:
    """The tenant's data key (raw 32 bytes) + a key-id LABEL, never the key
    material itself in the label.

    Mirrors services/http_triggers.py's `_ensure_tenant_encryption_key`:
    a tenant with no DEK yet gets one generated + wrapped for storage. The
    wrapped envelope lives on Tenant.encryption_key (already an encrypted
    column); the unwrapped bytes live only in this process, only for the
    duration of one seal/open call.
    """
    import models
    tenant = db.query(models.Tenant).filter(models.Tenant.id == int(tenant_id)).first()
    if tenant is None:
        raise ValueError(f"no tenant {tenant_id} for log encryption")
    kp = _key_provider()
    if not tenant.encryption_key:
        _plaintext, tenant.encryption_key = kp.generate_and_wrap_tenant_key(
            int(tenant_id), db=db)
        db.flush()
    unwrapped = kp.unwrap_tenant_key(tenant.encryption_key, int(tenant_id), db=db)
    # The unwrapped DEK is a Fernet key string (urlsafe b64, 32 raw bytes).
    # AESGCM wants raw bytes: derive them (HKDF, domain-separated) so a
    # leaked DEK string can never be replayed as an AESGCM key directly, and
    # so the 32-byte shape is guaranteed whatever the DEK's encoding is.
    from cryptography.hazmat.primitives.hashes import SHA256
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    raw = HKDF(algorithm=SHA256(), length=32,
               salt=b"mod-log-dek-salt-v1",
               info=b"mod-log-dek-v1").derive(unwrapped.encode("utf-8"))
    return raw, f"tenant:{int(tenant_id)}"


def seal_payload(db, tenant_id: int, payload: Any) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Encrypt one JSON payload for one tenant.

    Returns (envelope, nonce_b64, key_id_label) or (None, None, None) for an
    empty/None payload. Raises on a key failure — the CALLER
    (conversation_recording.record_call) owns the swallow + loud counter, so a
    broken key backend degrades to a metadata-only row, never a lost call.
    """
    if payload is None:
        return None, None, None
    raw_key, key_id = tenant_dek(db, tenant_id)
    nonce = os.urandom(12)
    pt = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ct = _aesgcm()(raw_key).encrypt(nonce, pt, b"")
    env = (_ENVELOPE_PREFIX
           + base64.urlsafe_b64encode(nonce).decode("ascii")
           + ":" + base64.urlsafe_b64encode(ct).decode("ascii"))
    return env, base64.urlsafe_b64encode(nonce).decode("ascii"), key_id


def open_payload(db, tenant_id: int, envelope: Optional[str]) -> Tuple[Optional[Any], bool]:
    """Open one envelope inside the read service (callers here are already
    permission-checked; see conversation_recording). Returns
    (payload, ok); (None, False) when the envelope cannot be opened (foreign
    key, rotated-away key, corrupt bytes) — never raises, never logs content.
    """
    if not envelope:
        return None, True
    if not envelope.startswith(_ENVELOPE_PREFIX):
        # A plaintext legacy row (written before this step): the lazy backfill
        # path handles those; an envelope-shaped read never sees this.
        return None, False
    try:
        body = envelope[len(_ENVELOPE_PREFIX):]
        nonce_b64, ct_b64 = body.split(":", 1)
        nonce = base64.urlsafe_b64decode(nonce_b64.encode("ascii"))
        ct = base64.urlsafe_b64decode(ct_b64.encode("ascii"))
        raw_key, _label = tenant_dek(db, tenant_id)
        pt = _aesgcm()(raw_key).decrypt(nonce, ct, b"")
        return json.loads(pt.decode("utf-8")), True
    except Exception as e:  # noqa: BLE001 — an unreadable body is reported, not crashed
        logger.warning("log_protection: envelope open failed (tenant=%s): %s",
                       tenant_id, type(e).__name__)
        return None, False


# ---------------------------------------------------------------------------
# 2. the tamper chain
# ---------------------------------------------------------------------------

def chain_inputs(row) -> Dict[str, Any]:
    """The canonical dict the row's HMAC is computed over: metadata + body
    HASHES only. Deliberately NOT the plaintext and NOT the ciphertext: the
    chain must survive a body erase (tombstone keeps the chain valid) and must
    not let a reader who can dump the table recompute nothing useful.

    `integrity_hash` / `previous_hash` / the ct columns are excluded from the
    inputs (previous_hash is folded in below, the way audit.py folds it).
    """
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "user_id": row.user_id,
        "stack_id": row.stack_id,
        "app_id": row.app_id,
        "api_key_id": row.api_key_id,
        "request_id": row.request_id,
        "model": row.model,
        "endpoint": row.endpoint,
        "stream": bool(row.stream),
        "status": row.status,
        "finish_reason": row.finish_reason,
        "prompt_tokens": row.prompt_tokens,
        "completion_tokens": row.completion_tokens,
        "truncated": bool(row.truncated),
        "size_bytes": row.size_bytes,
        "latency_ms": row.latency_ms,
        "request_sha256": row.request_sha256,
        "completion_sha256": row.completion_sha256,
        "body_key_version": row.body_key_version,
        "marking": row.marking,
        "data_class": row.data_class,
        "previous_hash": row.previous_hash or "",
    }


def compute_chain_hash(row) -> str:
    """HMAC-SHA256 over chain_inputs(row) with the platform chain key.

    Empty string when no chain key is configured (same posture as audit.py:
    unverifiable, not broken)."""
    key = _chain_key()
    if not key:
        return ""
    data_str = json.dumps(chain_inputs(row), sort_keys=True, default=str)
    return hmac.new(key, data_str.encode("utf-8"), hashlib.sha256).hexdigest()


def _previous_chain_hash(db, tenant_id: int, before_id: Optional[int] = None) -> str:
    """The tenant's most recent row's integrity_hash (the chain pointer),
    exactly the way audit._get_previous_hash reads PermissionAuditLog —
    ordered by id desc, empty string when there is no predecessor or the
    predecessor is itself unverifiable.

    `before_id` bounds the walk to rows strictly older than the row being
    stamped: the caller flushes the new row first (it needs its BIGSERIAL id,
    which is part of the hashed inputs), so the new row must not be its own
    predecessor."""
    import models
    M = models.LlmConversation
    q = db.query(M.integrity_hash).filter(M.tenant_id == int(tenant_id))
    if before_id is not None:
        q = q.filter(M.id < int(before_id))
    last = q.order_by(M.id.desc()).first()
    return last[0] if last and last[0] else ""


def stamp_chain(db, row) -> None:
    """Set previous_hash + integrity_hash for a row that has been flushed
    (so `row.id` exists) but not yet committed. The chain is therefore
    computed AT INSERT time, over metadata + body hashes only."""
    if row.id is None:
        raise ValueError("stamp_chain needs a flushed row (id is None)")
    row.previous_hash = _previous_chain_hash(db, row.tenant_id,
                                             before_id=row.id)
    row.integrity_hash = compute_chain_hash(row)


# ---------------------------------------------------------------------------
# 3. marking summary (best effort at record time)
# ---------------------------------------------------------------------------

def marking_summary(db, tenant_id: int, user_id: Optional[int]) -> Tuple[Optional[str], Optional[str]]:
    """(marking, data_class) for a new row — the honest best effort.

    Two inputs are available at record time and neither is the file marks
    themselves: the tenant's US-person enforcement switch (the GSEC FX.79
    master switch) and the caller's US-person attribute (GY.V2b UserSetting
    `export_control`). A row recorded by a non-US-person caller where US-person
    access is enforced is stamped so a log read can gate it like file content
    (slice C); `data_class` names the posture, never a copy of a label.

    The marking store and the attribute reader are PAID-only modules reached
    through `optional_paid`: where they are absent (Community Edition has no
    export-control feature) the row is stamped `general` and the read gate has
    nothing to enforce.

    Never raises: an unread setting or attribute yields the SAFE stamp
    (export_controlled) rather than a blank, because the read gate fails CLOSED
    for this log (unlike the file-content gate, which fails open on unread
    marks — documented in services/conversation_log_access.py).
    """
    try:
        from utils.paid_import import optional_paid
        _dm = optional_paid("services.data_markings")
        _dc = optional_paid("services.data_classification")
    except Exception:  # noqa: BLE001 - cannot tell: do not stamp a posture
        _dm = _dc = None
    if _dm is None or _dc is None:
        return None, "general"
    try:
        enforced = bool(_dm._us_person_enforced(db))
    except Exception:  # noqa: BLE001 — unread switch: assume enforced
        enforced = True
    if not enforced:
        return None, "general"
    try:
        attr = export_control_attribute(db, user_id, _dc)
    except Exception:  # noqa: BLE001 — unread attribute: stamp the SAFE value
        return "us_person_required", "export_controlled"
    if attr is None:                     # caller carries no export-control attribute
        return None, "general"
    return ("export_control_us_person" if attr else "export_control_non_us_person",
            "export_controlled")


def export_control_attribute(db, user_id, dc_module) -> Optional[bool]:
    """The caller's export-control attribute: True / False when the admin set
    one, None when the user carries none. RAISES when the store cannot be read
    (callers choose the fail-closed side)."""
    if user_id is None:
        return None
    import models
    row = (db.query(models.UserSetting.value)
           .filter(models.UserSetting.user_id == int(user_id),
                   models.UserSetting.key == dc_module.USER_SETTING_KEY).first())
    if row is None:
        return None
    value = row[0]
    return bool(isinstance(value, dict) and value.get("us_person") is True)


def tenant_uses_export_control(db, tenant_id: int, dc_module) -> bool:
    """True when ANY user of the tenant carries an export-control attribute
    (the tenant is using the feature). RAISES when unreadable."""
    import models
    q = (db.query(models.UserSetting.key)
         .join(models.User, models.User.id == models.UserSetting.user_id)
         .filter(models.User.tenant_id == int(tenant_id),
                 models.UserSetting.key == dc_module.USER_SETTING_KEY))
    return q.first() is not None


def verify_chain(db, tenant_id: int, batch_size: int = 2000) -> Dict[str, Any]:
    """Walk one tenant's rows in id order and verify the chain.

    A BREAK is a row whose own HMAC does not match its stored fields (tampered
    content). A previous_hash mismatch on an otherwise valid row is a LINK
    ANOMALY, not a break — the same honest posture as audit.verify_audit_chain:
    concurrent writers can interleave chain pointers, so pointers are reported,
    never used to cry wolf. Rows with an empty integrity_hash (written before
    the chain key existed) are counted unverifiable. Verification NEVER
    modifies or deletes rows.
    """
    import models
    M = models.LlmConversation
    out = {"tenant_id": int(tenant_id), "checked": 0, "breaks": [],
           "link_anomalies": 0, "unverifiable": 0, "chain_ok": True}
    expected_prev = ""
    last_id = 0
    while True:
        rows = (db.query(M).filter(M.tenant_id == int(tenant_id))
                .filter(M.id > last_id).order_by(M.id).limit(batch_size).all())
        if not rows:
            break
        for row in rows:
            out["checked"] += 1
            last_id = row.id
            if not row.integrity_hash:
                out["unverifiable"] += 1
                expected_prev = row.integrity_hash or ""
                continue
            recomputed = compute_chain_hash(row)
            if not recomputed:
                out["unverifiable"] += 1
                expected_prev = row.integrity_hash
                continue
            if not hmac.compare_digest(recomputed, row.integrity_hash):
                out["breaks"].append(row.id)
                out["chain_ok"] = False
            elif (row.previous_hash or "") != expected_prev:
                out["link_anomalies"] += 1
            expected_prev = row.integrity_hash
        if len(rows) < batch_size:
            break
    return out
