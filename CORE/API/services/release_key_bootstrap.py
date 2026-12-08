"""1049c — release signing key self-provisions per environment.

owner 10-12: "when I promote this (or someone else launches it) will this
work again on its own?" Each environment (dev/stage/prod/on-prem) must get
its OWN release signing keypair automatically on first boot — a dev key
must never sign a prod release, and nobody should have to remember to cut
one by hand.

``ensure_release_key()`` checks THIS environment's Vault for a release
signing key at KV v2 ``secret/release/cosign`` (field ``key``) — the exact
path/field CORE/Worker/internal/releases/publish.go:462-468 reads to sign
binaries and services/model_signing.py:53-54 reads to sign model digests.
If absent, it generates an ECDSA P-256 keypair (the format
CORE/Worker/internal/selfupdate/verify.go:59-76 parses as the PUBLIC key —
PKIX/SubjectPublicKeyInfo PEM, "BEGIN PUBLIC KEY" — and publish.go:480-501
parses as the PRIVATE key — SEC1 or PKCS8 PEM; this module writes SEC1,
"BEGIN EC PRIVATE KEY") and stores ``key`` (private PEM) + ``pub`` (public
PEM) there using KV v2 create semantics (``cas=0``) so a second API
replica racing the same check-then-generate can't clobber the key the
first one just wrote. It never overwrites an existing key, never
logs/prints key material, and never raises: Vault sealed / unreachable /
no-token / permission-denied (this environment's AppRole policy may not
yet grant secret/data/release/cosign — a separate task adds it) is a Warn
+ no-op, retried next startup — same philosophy as publish.go's
signingKeyFromVault: a missing capability degrades, it never blocks.

Vault access reuses the house pattern: ``utils/vault_client.read_kv_v2`` /
``write_kv_v2`` (utils/vault_client.py:72,82) for KV v2, and the per-module
``_vault_token()`` VAULT_AGENT_TOKEN_PATH convention already copied into
services/key_rotation_status.py:59 and services/db_password_rotation.py:140
— no new env var.

Platform setting (auto-registers; re-import safe)::

    release.key_autoprovision   (bool, default True)
"""
from __future__ import annotations

import logging
import os
from typing import Optional, Tuple

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

import services.platform_settings as _psr_reg
from utils import vault_client

logger = logging.getLogger(__name__)

PSR_GROUP = "release"
AUTOPROVISION_KEY = "release.key_autoprovision"

_psr_reg.register(
    AUTOPROVISION_KEY,
    bool,
    True,
    group=PSR_GROUP,
    description="1049c — auto-generate this environment's own release "
                "signing keypair in Vault (secret/release/cosign) on "
                "startup when one doesn't already exist. Each environment "
                "provisions its own key; one is never copied/promoted "
                "from another environment.",
)

VAULT_PATH = "release/cosign"
RELEASE_SIGNER_KEY_PATH = "release-signer/cosign"
RELEASE_SIGNER_PUB_PATH = "release-signer/pub"


# F30 (12-04): set by ensure_release_key on every call. True when the call
# skipped for a reason that can clear by itself (Vault sealed/unreachable, the
# vault-agent token file not written yet, a Vault read/write error); False for
# done / key already present / autoprovision disabled / non-transient failure.
_last_retryable = False
# True while ensure_release_key_with_retry is looping: repeated transient skips
# then log at DEBUG (the loop itself logs once per state change).
_quiet_skips = False


def _skip_warn(msg, *args):
    (logger.debug if _quiet_skips else logger.warning)(msg, *args)


# Retry cadence for ensure_release_key_with_retry: fast for the first ~10 min
# (the vault-agent sidecar usually writes its token within seconds of the API
# starting), then a slow steady poll. Never gives up: a daemon thread.
RETRY_FAST_INTERVAL_S = 15.0
RETRY_FAST_WINDOW_S = 600.0
RETRY_SLOW_INTERVAL_S = 300.0


def _vault_token() -> Optional[str]:
    """The Vault Agent token the container mounts, or None.

    Same path/env convention as services/key_rotation_status.py:59 and
    services/db_password_rotation.py:140; the token bytes are never
    logged, returned as a value, or audited."""
    path = os.getenv("VAULT_AGENT_TOKEN_PATH", "/run/vault/token")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            token = fh.read().strip()
        if token:
            return token
    except OSError:
        pass
    # 1.1.4 SIGN-CE: Community Edition has no vault-agent sidecar; the API logs
    # in with its core-api AppRole (utils.openbao_client.get_vault_token). An
    # operator-pinned agent path (paid/dev compose) never falls through to the
    # AppRole login: get_vault_token returns None for a pinned-but-empty path.
    getter = getattr(vault_client, "get_vault_token", None)
    if getter is None:
        return None
    try:
        return getter() or None
    except Exception:
        return None


def _generate_keypair() -> Tuple[str, str]:
    """ECDSA P-256 keypair as PEM text: (private_pem, public_pem).

    private_pem is SEC1 (PEM label "EC PRIVATE KEY"
    — cryptography's PrivateFormat.TraditionalOpenSSL for an EC key), one
    of the two encodings CORE/Worker/internal/releases/publish.go:485-501
    (parseECPrivateKeyPEM) accepts. public_pem is PKIX/SubjectPublicKeyInfo
    ("-----BEGIN PUBLIC KEY-----"), the only encoding
    CORE/Worker/internal/selfupdate/verify.go:59-76 (parsePublicKey,
    x509.ParsePKIXPublicKey) accepts."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    pub_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    return priv_pem, pub_pem


def _read_optional(path: str, token: str) -> dict:
    """KV v2 read where a missing secret (HTTP 404) means "absent" -> {}.
    Any other failure (403, 5xx, network) still raises VaultError so the
    caller can tell "not provisioned yet" from "not allowed" (F14: on a
    fresh install the legacy path 404s, which used to be read as a failure
    and skip provisioning forever)."""
    try:
        return vault_client.read_kv_v2(path, token) or {}
    except vault_client.VaultError as exc:
        if "HTTP 404" in str(exc):
            return {}
        raise


def _is_forbidden(exc: Exception) -> bool:
    return "HTTP 403" in str(exc)


def _write_pub_copy(token: str, pub_pem: str) -> bool:
    """Create-only (cas=0) write of the public half at release-signer/pub,
    the path get_public_key() and the worker bootstrap read. Never raises;
    an already-present copy (Vault answers 400) is fine."""
    try:
        vault_client._request(
            "POST",
            f"/v1/secret/data/{RELEASE_SIGNER_PUB_PATH}",
            token=token,
            json={"data": {"pub": pub_pem}, "options": {"cas": 0}},
            timeout=10,
        )
        return True
    except vault_client.VaultError as exc:
        logger.warning(
            "release key: public copy at secret/%s not written (may already "
            "exist): %s", RELEASE_SIGNER_PUB_PATH, exc,
        )
        return False


def _heal_pub_copy(token: str, key_entry: dict) -> None:
    """The private-key entry exists: make sure release-signer/pub exists
    too (installs provisioned before F14 only have the key entry). Derives
    the public half from the stored entry; never overwrites."""
    pub_pem = key_entry.get("pub")
    if not pub_pem:
        try:
            private_key = serialization.load_pem_private_key(
                key_entry["key"].encode(), password=None
            )
            pub_pem = private_key.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            ).decode()
        except Exception:
            logger.warning("release key: could not derive public half")
            return
    try:
        have = _read_optional(RELEASE_SIGNER_PUB_PATH, token)
    except vault_client.VaultError:
        return
    if not have.get("pub"):
        _write_pub_copy(token, pub_pem)


def ensure_release_key(db=None) -> bool:
    """Idempotent startup bootstrap. Generates and stores this
    environment's release signing keypair ONLY if Vault has none yet at
    ``secret/release-signer/cosign``. Never overwrites, never raises, never logs
    key material. Returns True only when a NEW key was generated+stored on
    this call (False for every no-op / skip / failure path).

    ``db=None`` opens and closes its own short session (the house
    pattern other startup bootstraps use, e.g.
    services/db_password_rotation.py:235-236); tests pass a session
    (the db_session fixture) to avoid touching the live DB."""
    global _last_retryable
    _last_retryable = False
    own_db = db is None
    if own_db:
        from database import SessionLocal
        db = SessionLocal()
    try:
        if not _psr_reg.get_setting(AUTOPROVISION_KEY, db=db):
            logger.info(
                "release key autoprovision disabled (%s=False); skipping",
                AUTOPROVISION_KEY,
            )
            return False

        try:
            sealed = vault_client.get_seal_status()
        except Exception:
            sealed = "unknown"
        if sealed != "unsealed":
            _skip_warn(
                "release key autoprovision skipped: Vault seal status=%s",
                sealed,
            )
            _last_retryable = True
            return False

        token = _vault_token()
        if not token:
            _skip_warn(
                "release key autoprovision skipped: no Vault agent token "
                "available (VAULT_AGENT_TOKEN_PATH unreadable)"
            )
            _last_retryable = True
            return False

        # The release-signer path is the one every policy (CE v9 and paid)
        # grants the API role. 404 = not provisioned yet; any other failure
        # (403 included) is a REAL error here, so retry instead of guessing.
        try:
            existing_new = _read_optional(RELEASE_SIGNER_KEY_PATH, token)
        except vault_client.VaultError as exc:
            _skip_warn(
                "release key autoprovision skipped: could not read "
                "secret/%s: %s", RELEASE_SIGNER_KEY_PATH, exc,
            )
            _last_retryable = True
            return False
        if existing_new.get("key"):
            _heal_pub_copy(token, existing_new)
            logger.info(
                "release signing key already present at secret/%s; "
                "not overwriting", RELEASE_SIGNER_KEY_PATH,
            )
            return False

        # Legacy path secret/release/cosign (migration source only). The CE
        # OpenBao policy (v9) deliberately does NOT grant the API role read
        # on it: that private key must never be readable by the API role in
        # CE. So 403 here means "no legacy key to migrate" exactly like 404
        # (a fresh CE install); only a real error (5xx, network) retries.
        try:
            existing_legacy = _read_optional(VAULT_PATH, token)
        except vault_client.VaultError as exc:
            if _is_forbidden(exc):
                logger.info(
                    "release key: legacy path secret/%s not readable by "
                    "this role (HTTP 403, CE policy): no legacy key to "
                    "migrate; provisioning a new key at secret/%s",
                    VAULT_PATH, RELEASE_SIGNER_KEY_PATH,
                )
                existing_legacy = {}
            else:
                _skip_warn(
                    "release key autoprovision skipped: could not read "
                    "secret/%s: %s", VAULT_PATH, exc,
                )
                _last_retryable = True
                return False

        if existing_legacy.get("key"):
            # Legacy path has a key — copy it ONCE to the new path with
            # cas=0 so every already-published signature stays valid.
            priv_pem = existing_legacy["key"]
            try:
                from cryptography.hazmat.primitives import serialization
                from cryptography.hazmat.primitives.asymmetric import ec as ec_mod
                private_key = serialization.load_pem_private_key(
                    priv_pem.encode(), password=None, backend=None
                )
                pub_pem = private_key.public_key().public_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PublicFormat.SubjectPublicKeyInfo,
                ).decode()
            except Exception:
                logger.exception(
                    "release key migration: could not derive public key "
                    "from legacy private key — skipping migration"
                )
                return False
            try:
                vault_client._request(
                    "POST",
                    f"/v1/secret/data/{RELEASE_SIGNER_KEY_PATH}",
                    token=token,
                    json={"data": {"key": priv_pem, "pub": pub_pem},
                          "options": {"cas": 0}},
                    timeout=10,
                )
            except vault_client.VaultError as exc:
                logger.warning(
                    "release key migration failed to write secret/%s "
                    "(may already exist): %s", RELEASE_SIGNER_KEY_PATH, exc,
                )
                _last_retryable = True
                return False
            _write_pub_copy(token, pub_pem)
            logger.info(
                "release signing key migrated from secret/%s to %s",
                VAULT_PATH, RELEASE_SIGNER_KEY_PATH,
            )
            return True

        priv_pem, pub_pem = _generate_keypair()

        try:
            # KV v2 create-only write (cas=0): Vault 400s this if a version
            # already exists, which is exactly what we want if a second API
            # replica won the same check-then-generate race — reach into
            # vault_client._request directly (same helper
            # services/db_password_rotation.py:183 already calls by name)
            # since write_kv_v2() has no options/cas parameter to extend.
            vault_client._request(
                "POST",
                f"/v1/secret/data/{RELEASE_SIGNER_KEY_PATH}",
                token=token,
                json={"data": {"key": priv_pem, "pub": pub_pem},
                      "options": {"cas": 0}},
                timeout=10,
            )
        except vault_client.VaultError as exc:
            logger.warning(
                "release key autoprovision failed to write secret/%s "
                "(may already be provisioned by a concurrent process): %s",
                RELEASE_SIGNER_KEY_PATH, exc,
            )
            _last_retryable = True
            return False

        _write_pub_copy(token, pub_pem)

        try:
            import audit
            import models
            audit.log_security_event(
                db,
                action=models.AuditAction.KEY_ROTATED,
                tenant_id=audit.PLATFORM_AUDIT_TENANT_ID,
                metadata={
                    "event": "release_key.generated",
                    "kv_path": RELEASE_SIGNER_KEY_PATH,
                    "setting": AUTOPROVISION_KEY,
                },
            )
        except Exception:
            logger.exception(
                "release_key.generated audit write failed (key is still "
                "stored in Vault)"
            )

        logger.info(
            "release signing key generated and stored at secret/%s",
            RELEASE_SIGNER_KEY_PATH,
        )
        return True
    except Exception:
        logger.exception("release key autoprovision failed unexpectedly")
        return False
    finally:
        if own_db:
            db.close()


def get_public_key() -> Optional[str]:
    """Read-only fetch of THIS environment's release public key PEM from
    Vault, or None if Vault is sealed/unreachable/has no key yet. Never
    reads or returns the private key field."""
    try:
        if vault_client.get_seal_status() != "unsealed":
            return None
    except Exception:
        return None
    token = _vault_token()
    if not token:
        return None
    # Read new path first, then fall back to deriving from legacy key.
    try:
        new_entry = vault_client.read_kv_v2(RELEASE_SIGNER_PUB_PATH, token)
    except vault_client.VaultError:
        new_entry = {}
    if new_entry.get("pub"):
        return new_entry["pub"]
    try:
        legacy_entry = vault_client.read_kv_v2(VAULT_PATH, token)
    except vault_client.VaultError:
        return None
    if legacy_entry.get("key"):
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import ec as ec_mod
            private_key = serialization.load_pem_private_key(
                legacy_entry["key"].encode(), password=None, backend=None
            )
            pub = private_key.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            ).decode()
            return pub
        except Exception:
            return None
    return None


def ensure_release_key_with_retry(
    *,
    sleep=None,
    monotonic=None,
    ensure=None,
    max_attempts: Optional[int] = None,
) -> bool:
    """F30: run ensure_release_key, and keep retrying (bounded cadence, never
    blocking startup: call this from a daemon thread) while the skip reason
    is transient, e.g. the vault-agent token is not on disk yet.

    Returns the final ensure_release_key result (True = a key was generated
    or migrated by this loop). ``sleep`` / ``monotonic`` / ``ensure`` are
    injectable for tests; ``max_attempts`` caps the loop (tests only; None =
    until a non-retryable outcome). Logs once per state change (retrying <->
    settled), not once per attempt.
    """
    import time as _time

    sleep = sleep or _time.sleep
    monotonic = monotonic or _time.monotonic
    ensure = ensure or ensure_release_key
    global _quiet_skips
    started = monotonic()
    try:
        return _retry_loop(started, monotonic, sleep, ensure, max_attempts)
    finally:
        _quiet_skips = False


def _retry_loop(started, monotonic, sleep, ensure, max_attempts) -> bool:
    global _quiet_skips
    attempts = 0
    announced = False
    while True:
        attempts += 1
        result = bool(ensure())
        if not _last_retryable:
            if announced:
                logger.info(
                    "release key bootstrap settled after %d attempt(s)", attempts
                )
            return result
        if max_attempts is not None and attempts >= max_attempts:
            return result
        if not announced:
            logger.warning(
                "release key bootstrap not ready (Vault/agent token); "
                "retrying in the background every %ds for %ds, then every %ds",
                int(RETRY_FAST_INTERVAL_S), int(RETRY_FAST_WINDOW_S),
                int(RETRY_SLOW_INTERVAL_S),
            )
            announced = True
            _quiet_skips = True
        elapsed = monotonic() - started
        sleep(
            RETRY_FAST_INTERVAL_S if elapsed < RETRY_FAST_WINDOW_S
            else RETRY_SLOW_INTERVAL_S
        )
