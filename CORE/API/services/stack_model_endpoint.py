"""CE-safe stack model resolution — served names + reachable base URL.

GX.S5 (`/v1/llm/chat/completions`) and n7 ("Stack model call") resolve a
tenant's model against the tenant's own Persistent Stacks. That logic used to
live in two non-CE modules (`services.llm_idle.served_models`,
`routers.ai_config._stack_custom_base_url`), so on CE every model call 404ed
even when the tenant had a running stack serving it.

The logic itself is pure: it reads only the stack row's own fields
(`compose_spec`, `mesh_endpoints`, `lb_endpoint`, `target_worker`) plus the
target worker's `hardware_specs.advertise_address`. Nothing here is edition
dependent, so it now has ONE home — this file — and both editions import it.
`services.llm_idle` and `routers.ai_config` keep their names as thin
re-exports/delegates so every existing caller (and test) is unchanged.

Imports: `models` + stdlib only. No denied module is imported here.
"""
from __future__ import annotations

import logging
import socket
import threading
from typing import List, Optional

import models

logger = logging.getLogger(__name__)

_MESH_RESOLVE_BUDGET_S = 1.0


def _serve_name_flags(cmd) -> Optional[str]:
    """The name a serve command declares for the model it loads.

    `--served-model-name` (vLLM) and `--alias` / `-a` (llama-server) are the
    two engines' SERVE-name flags: both name exactly what the OpenAI-compatible
    endpoint accepts in the `model` field, so both are join keys. The engines'
    model-source flags are NOT: `--model` is vLLM's repo id, which it serves
    under ONLY when it declares no served name, and llama's `-m` is a
    filesystem path, never a name a caller could send.
    """
    for flag in ("--served-model-name", "--alias", "-a"):
        if flag in cmd:
            i = cmd.index(flag)
            if i + 1 < len(cmd):
                return str(cmd[i + 1])
    return None


def served_model_for_service(spec) -> Optional[str]:
    """The model name ONE service serves, by the same precedence
    `served_models` uses: serve-name flag, else `--model`, else the
    service's own `x-mod.served.model`. None when it declares none."""
    cmd = (spec or {}).get("command") or []
    if isinstance(cmd, str):
        cmd = cmd.split()
    name = _serve_name_flags(cmd)
    if name is None and "--model" in cmd:
        i = cmd.index("--model")
        if i + 1 < len(cmd):
            name = str(cmd[i + 1])
    if name is None:
        name = served_model_ref({"services": {"_": spec or {}}})
    return str(name) if name else None


def served_models(stack) -> List[str]:
    """Model names a stack serves, from its compose command.

    Per service, in precedence order: a serve-name flag (`--served-model-name`
    for vLLM, `--alias`/`-a` for llama-server — what
    `services/llm_serving_render.py` renders for llama.cpp stacks), else
    `--model` (vLLM serves under the HF repo id when it declares no served
    name), else the explicit `x-mod.served.model` the compose declares (the
    same field `served_model_ref` reads) for engines whose name appears in no
    flag at all. A stack that declares none of these serves NO name: it stays
    invisible to `/v1/llm/chat/completions`, which 404s with the tenant's
    available-model list rather than guessing a name.
    """
    out: List[str] = []
    services = ((stack.compose_spec or {}).get("services") or {})
    for svc in services.values():
        cmd = (svc or {}).get("command") or []
        if isinstance(cmd, str):
            cmd = cmd.split()
        name = _serve_name_flags(cmd)
        if name is None and "--model" in cmd:
            i = cmd.index("--model")
            if i + 1 < len(cmd):
                name = str(cmd[i + 1])
        if name is None:
            name = served_model_ref({"services": {"_": svc or {}}})
        if name:
            out.append(str(name))
    return out


def served_model_ref(compose_spec: Optional[dict]) -> Optional[str]:
    """The model reference a compose spec serves, read off `x-mod.served.model`
    — the same field `managed_ai_wanted_models` reads. First service that
    declares one; the generator and reasoner specs each declare exactly one
    service, so there is never a second to disagree with the first.
    """
    for svc in ((compose_spec or {}).get("services") or {}).values():
        ref = ((svc.get("x-mod") or {}).get("served") or {}).get("model")
        if ref:
            return ref
    return None


def _service_port(spec) -> int:
    cmd = (spec or {}).get("command") or []
    if isinstance(cmd, str):
        cmd = cmd.split()
    if "--port" in cmd:
        i = cmd.index("--port")
        if i + 1 < len(cmd):
            try:
                return int(cmd[i + 1])
            except (TypeError, ValueError):
                pass
    return 8000


def _name_resolves(host: str, budget: float = _MESH_RESOLVE_BUDGET_S) -> bool:
    """True when `host` resolves within `budget` seconds. `getaddrinfo` has no
    timeout knob, so it runs on a daemon thread we stop waiting for. Evaluated
    once per `custom_base_url` call (no cross-call cache)."""
    verdict: dict = {}

    def _probe() -> None:
        try:
            socket.getaddrinfo(host, None)
            verdict["ok"] = True
        except OSError:
            verdict["ok"] = False

    t = threading.Thread(target=_probe, daemon=True)
    t.start()
    t.join(budget)
    return bool(verdict.get("ok"))


def _fixed_host_port(spec: Optional[dict], svc: str, target: int) -> Optional[int]:
    """The HOST port for `svc` from the compose's top-level
    `x-mod.host_ports` (integer `host` only; `host: "any"` is allocated at
    deploy and read from the recorded mappings instead), else the service's
    own `x-mod.ports`."""
    xmod = (spec or {}).get("x-mod")
    entries = [e for e in ((xmod or {}).get("host_ports") or [])
               if isinstance(e, dict) and e.get("service") == svc]
    entries.sort(key=lambda e: 0 if e.get("target") == target else 1)
    for e in entries:
        host = e.get("host")
        if isinstance(host, int) and not isinstance(host, bool) and 1 <= host <= 65535:
            if e.get("target") in (None, target) or len(entries) == 1:
                return host
    svc_ports = (((spec or {}).get("services") or {}).get(svc) or {}) \
        .get("x-mod", {}) or {}
    for v in (svc_ports.get("ports") or []):
        try:
            host = int(v.get("host") if isinstance(v, dict) else str(v).split(":")[0])
        except (TypeError, ValueError):
            continue
        if 1 <= host <= 65535:
            return host
    return None


def _lan_fallback_url(st, db, svc: str, container_port: int) -> Optional[str]:
    """`http://<worker LAN ip>:<published host port>` for a stack on a remote
    same-site (network_zone local) worker, else None. The address gate is
    `app_routing.worker_lan_address` (private IPs only; the same helper the
    stack-call LAN dial uses)."""
    from services import app_routing  # lazy: keeps this module's import light

    ip = app_routing.worker_lan_address(st, db)
    if not ip:
        return None
    port = (app_routing._published_host_port(st, svc, container_port)
            or _fixed_host_port(st.compose_spec, svc, container_port)
            or container_port)
    logger.info("llm lan fallback: stack=%s worker=%s address=%s port=%s",
                getattr(st, "id", None), st.target_worker, ip, port)
    return f"http://{ip}:{port}"


def custom_base_url(st, db, model: Optional[str] = None) -> Optional[str]:
    """A reachable base URL for a NON-managed stack: the mesh MagicDNS name of
    the service that serves the model, else the legacy published port, else
    the hosting worker's advertised address. No new probing — the reachability
    verdict reuses `_host_resolves` on whatever this returns.

    `model` (optional) picks the service in a multi-model stack: the mesh
    service whose OWN served name equals it (name, port and LAN fallback all
    come from that service). With `model` None, or no mesh service matching
    it, the first-match choice below is unchanged.
    """
    served = served_models(st)
    mesh = st.mesh_endpoints or {}
    chosen = None
    chosen_svc = None
    port = 8000
    services = ((st.compose_spec or {}).get("services") or {})
    if model:
        for svc, spec in services.items():
            ep = mesh.get(svc)
            if not (isinstance(ep, dict) and ep.get("magicdns_name")):
                continue
            if served_model_for_service(spec) == model:
                chosen = ep["magicdns_name"]
                chosen_svc = svc
                port = _service_port(spec)
                break
    for svc, spec in (services.items() if chosen is None else ()):
        ep = mesh.get(svc)
        if not (isinstance(ep, dict) and ep.get("magicdns_name")):
            continue
        if served_model_ref({"services": {svc: spec}}) or \
                any(n in ((spec or {}).get("command") or []) for n in served):
            chosen = ep["magicdns_name"]
            chosen_svc = svc
            port = _service_port(spec)
            break
        if chosen is None:
            chosen = ep["magicdns_name"]
            chosen_svc = svc
            port = _service_port(spec)
    if chosen:
        # The mesh name wins when it resolves. A dev/LAN site has no mesh
        # relay, so the name is unresolvable from the API: dial the same-site
        # worker's LAN address + the service's published host port instead.
        # No LAN candidate -> keep the mesh URL (verdict unchanged).
        if not _name_resolves(str(chosen)):
            lan = _lan_fallback_url(st, db, chosen_svc, port)
            if lan:
                return lan
        return f"http://{chosen}:{port}"
    # Legacy: published port on the worker host.
    if st.lb_endpoint:
        host, _, port = st.lb_endpoint.partition(":")
        if host:
            return f"http://{host}:{port or 8000}"
    if not st.target_worker:
        return None
    try:
        worker = (
            db.query(models.WorkerLicense)
            .filter(models.WorkerLicense.worker_name == st.target_worker)
            .first()
        )
        addr = ((worker.hardware_specs or {}).get("advertise_address")
                if worker is not None else None)
    except Exception:  # noqa: BLE001
        addr = None
    if addr:
        return f"http://{addr}:8000"
    return None
