"""BUILD-MODEL-ENDPOINT-AUTH-113 — a model stack that REQUIRES a key, and the key MOD sends.

Dorothy's finding (12-01 read-only trace): `POST /v1/llm/chat/completions` dials a
tenant's own model stack over the mesh and sends NO `Authorization` header, so
anything that can reach the model port on the mesh can call that tenant's model
directly — a chat model that sees other people's conversations. The managed-AI
stacks already carry a bearer key (`LLAMA_API_KEY` / `VLLM_API_KEY` via a vault
ref in `services/managed_ai_stacks.py`), but nothing FORWARDS that key on the
proxy call, and nothing lets an ordinary tenant stack opt in at all.

Design (the simplest sound one, and the one this module implements):

  * Opt-in is per SERVICE, on the compose the author already edits:
    `x-mod.model_auth: true`. No new route, no new DB column, no migration.
  * The key is ONE value per stack, stored in the tenant's OWN vault namespace
    under the stack-variables path convention —
    `tenants/<tenant_id>/stacks/<stack_name>/vars/MODEL_API_KEY` — the same
    namespace `services/stack_variables.py` writes and the `api-tenant-secrets`
    approle policy already grants. MOD GENERATES it (fresh `secrets.token_urlsafe`)
    the first time the stack deploys with the flag on; the author never pastes
    one, so there is nothing to paste into a compose snapshot or a `ps`.
  * Delivery to the container rides the EXISTING deploy secret channel:
    `_resolve_stack_secrets` returns `{service: {ENV: value}}` and
    `_compose_yaml_with_vars` injects it into the WORKER-bound compose copy only.
    The stored `compose_spec` keeps just the flag. The env name is the engine's
    OWN native key variable — llama.cpp reads `LLAMA_API_KEY`, vLLM reads
    `VLLM_API_KEY`, TEI reads `API_KEY` — so no `--api-key` value ever lands on
    a command line (a `ps` shows the flag, not the secret).
  * The proxy reads the SAME vault value for the SAME tenant's stack and sends
    `Authorization: Bearer <key>` on both the non-stream and the stream call.
    Tenant-pinned: the reader is handed the caller's own stack row, so another
    tenant's key can never be dialed (the resolver that picked the base URL is
    already tenant-scoped).
  * Stacks WITHOUT the flag are byte-identical to today: no header, no vault
    write, no env. No quantity caps, no licence gate.

Mesh-ACL alternative (documented, NOT taken as the default): `services/mesh_acl.py`
generates the Headscale default-deny policy from each stack's egress posture, so
`egress: {mode: "api"}` on a model stack grants it ONLY the manager-API tag —
nothing else on the mesh can dial the model port at all. That is the STRONGER
isolation and it is what an operator should ALSO turn on for a model stack
(recommended: both — the ACL closes the reachability hole, the key closes the
hole for anything that legitimately shares the mesh, e.g. a relay or another
tenant's worker on the same anchor). The ACL alone cannot protect the port once
a peer is allowed to reach it (a relay must reach it to serve the stack-call
path), and it cannot survive a port that is also published to a host, so the
key is the mechanism that holds in every topology.

CE-safe: imports `models` + stdlib only at module load; the Vault client is
imported lazily inside the functions (same posture as `stack_variables.py`).
"""
from __future__ import annotations

import os
import re
import secrets as _secrets
from typing import Any, Dict, Optional

#: The vault var name under the stack's own `vars/` namespace — the same
#: convention `services/stack_variables.py::_vault_path` writes
#: (`tenants/<tid>/stacks/<name>/vars/<NAME>`), so the key sits in the
#: namespace the `api-tenant-secrets` approle policy already grants and a
#: stack author gets no new permission at all.
MODEL_API_KEY_VAR = "MODEL_API_KEY"

#: The env name each engine reads its bearer key from NATIVELY (no CLI value):
#: llama.cpp `LLAMA_API_KEY` (verified against server-cuda in
#: services/managed_ai_stacks.py), vLLM `VLLM_API_KEY` (its documented CLI
#: fallback), TEI `API_KEY`.
_ENV_BY_ENGINE = (
    (("vllm", "vllm-openai"), "VLLM_API_KEY"),
    (("text-embeddings-router", "tei-", "tokenizers"), "API_KEY"),
)
_DEFAULT_ENV = "LLAMA_API_KEY"

#: Strata engine (ghcr.io/niko1221/strata, harbor .../strata-hip, ...) reads
#: its bearer key natively from `API_KEY` (401 'missing or wrong API key'
#: without it). Matched on the image ref's NAME component only: the last path
#: segment must be `strata` or `strata-<variant>`, optionally followed by a
#: tag/digest, so unrelated words (`stratagem`, `datastrata-x`) never match.
_STRATA_IMAGE_RE = re.compile(r"(?:^|/)strata(?:-[a-z0-9._]+)?(?:[:@]|$)")
_STRATA_ENV = "API_KEY"

_KEY_BYTES = 32  # token_urlsafe(32) -> ~43 chars, same as every other MOD key


def _model_auth_flag(svc: Any) -> bool:
    """True when a service opts in (`x-mod.model_auth: true`)."""
    if not isinstance(svc, dict):
        return False
    xmod = svc.get("x-mod")
    if not isinstance(xmod, dict):
        return False
    return xmod.get("model_auth") is True


def model_auth_services(spec: Any) -> list:
    """Service names in a compose that opt in to requiring a key."""
    out = []
    for name, svc in ((spec or {}).get("services") or {}).items():
        if _model_auth_flag(svc):
            out.append(name)
    return out


def model_auth_declared(spec: Any) -> bool:
    """True when ANY service in the compose opts in."""
    return bool(model_auth_services(spec))


def _engine_env(svc: Any) -> str:
    """The env name THIS service's engine reads its key from."""
    cmd = (svc or {}).get("command") or []
    if isinstance(cmd, str):
        cmd = cmd.split()
    blob = " ".join(str(c).lower() for c in cmd)
    image = str((svc or {}).get("image") or "").lower()
    if _STRATA_IMAGE_RE.search(image):
        return _STRATA_ENV
    for names, env in _ENV_BY_ENGINE:
        if any(n in blob or n in image for n in names):
            return env
    return _DEFAULT_ENV


def engine_auth_supported(svc: Any) -> bool:
    """F-3: a service that declares `x-mod.model_auth` must use an engine whose
    native key env we actually inject. Guessing `_DEFAULT_ENV` for any unknown
    engine leaves the model port unauthenticated while MOD believes it is
    protected. `_DEFAULT_ENV` is accepted only for a recognised llama.cpp-style
    engine (image or command name matching `llama`), never a custom server."""
    cmd = (svc or {}).get("command") or []
    if isinstance(cmd, str):
        cmd = cmd.split()
    blob = " ".join(str(c).lower() for c in cmd)
    image = str((svc or {}).get("image") or "").lower()
    return _engine_env(svc) != _DEFAULT_ENV or (
        "llama" in blob or "llama" in image)


def vault_path(stack) -> str:
    """The stack's OWN vault path for its model key. Tenant-pinned by
    construction: it is built off the stack row's own `tenant_id`/`name`."""
    return f"tenants/{stack.tenant_id}/stacks/{stack.name}/vars/{MODEL_API_KEY_VAR}"


def _vault_read(path: str) -> Optional[str]:
    """Read `{value: ...}` from the API's own Openbao approle. Returns None
    when Vault is not configured or the path is empty — the CALLER decides
    whether that is "no key yet" (generate) or "fail closed"."""
    role_id = os.getenv("VAULT_APPROLE_ROLE_ID", "")
    secret_id = os.getenv("VAULT_APPROLE_SECRET_ID", "")
    if not (role_id and secret_id):
        return None
    from utils.vault_client import approle_login, read_kv_v2, VaultError
    try:
        token = approle_login(role_id=role_id, secret_id=secret_id)
        data = read_kv_v2(path, token=token)
    except VaultError:
        return None
    except Exception:  # noqa: BLE001 — F-1: a non-Vault client error must fail
        return None       # closed as a 503, never escape as an unhandled 500
    if not isinstance(data, dict):
        return None
    value = data.get("value")
    if value is None:
        return None
    if data.get("b64"):
        import base64
        try:
            return base64.b64decode(str(value)).decode("utf-8")
        except Exception:  # noqa: BLE001
            return None
    return str(value)


def _vault_write(path: str, value: str) -> bool:
    """Write the generated key. True on success, False when Vault is
    unreachable/not configured (the caller fails closed, never ships a
    stack that starts with no auth where a key was promised)."""
    role_id = os.getenv("VAULT_APPROLE_ROLE_ID", "")
    secret_id = os.getenv("VAULT_APPROLE_SECRET_ID", "")
    if not (role_id and secret_id):
        return False
    from utils.vault_client import approle_login, write_kv_v2, VaultError
    try:
        token = approle_login(role_id=role_id, secret_id=secret_id)
        write_kv_v2(path, token=token, data={"value": value})
    except VaultError:
        return False
    except Exception:  # noqa: BLE001 — F-1: unexpected client error must fail
        return False      # closed as a 502 on deploy, never an unhandled 500
    return True


def read_model_auth_key(stack) -> Optional[str]:
    """The stack's model key as it stands today, or None (no key yet / Vault
    down). NEVER generates, NEVER raises: this is the proxy-side reader, and a
    stack that has no key is simply called exactly as it is today (no header).
    The value is returned to be put in one request header — it is never
    returned by a route, never logged, never written to a DB row."""
    return _vault_read(vault_path(stack))


def resolve_model_auth(stack) -> Dict[str, Dict[str, str]]:
    """Deploy-time bundle for the opted-in services: {service: {ENV: key}}.

    Generates + stores the key on first deploy when it is missing. Fails closed
    (raises `ModelAuthError`) when a stack promises a key but Vault cannot hold
    one — a stack must never start serving with no auth because a vault write
    silently failed. Returns {} when nothing opts in (byte-identical deploy).
    """
    services = model_auth_services(stack.compose_spec)
    if not services:
        return {}
    path = vault_path(stack)
    key = _vault_read(path)
    if key is None:
        key = _secrets.token_urlsafe(_KEY_BYTES)
        if not _vault_write(path, key):
            raise ModelAuthError(
                f"stack {getattr(stack, 'id', '?')} declares x-mod.model_auth "
                "but its model key could not be stored in Vault")
    svc_map = (stack.compose_spec or {}).get("services") or {}
    return {svc: {_engine_env(svc_map.get(svc) or {}): key} for svc in services}


class ModelAuthError(Exception):
    """A stack promised a key but one could not be stored/resolved."""
