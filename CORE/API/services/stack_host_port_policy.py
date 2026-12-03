"""Stacks never publish a port on the HOST by default (owner rule, 12-02).

A stack that needs an address is an App (routed through MOD: tenant pin,
identity, logging, failover). A stack whose compose spec publishes a service
port on the host — `x-mod.host_ports` entries (fixed or `host: "any"`), or a
service-level `ports:` mapping that will actually be rendered — bypasses all
of that, so the stack create / definition PUT / deploy gate REFUSES it.

Exception route (both halves required):
  * a platform admin acknowledged the service
    (`POST /stacks/{id}/acknowledge-host-access`, stored as the service's
    `x-mod.admin_ack`, the same marker the other host-access constructs use).
    FIX-REVIEW-HOSTPORT-GRANTS-113 (finding 9): the host-port exception needs
    its OWN ack scope — `x-mod.admin_ack.scope == "host_ports"`. An ack that
    only covers the other host-access constructs (`devices`, `group_add`,
    `security_opt`, ...) must NOT open a published port, so the marker's scope
    is checked here and written by the ack endpoint per construct.
  * the platform setting `stacks.allow_host_ports` is true — EXCEPT for stacks
    owned by the platform tenant (model stacks, the gateway, website stacks),
    where the admin acknowledgement alone is the exception, so the fleet does
    not break on its next deploy.

MODE (platform setting `stacks.host_ports_enforce`, observe|enforce, default
OBSERVE): on every install whose stacks run on the embedded worker, MOD itself
reaches an exposed stack service ONLY through its published host port
(`x-mod.host_ports` host:any), so refusing it would break stack-call and App
routes. In observe mode a publishing spec is allowed and logs the loud
WARNING once per stack+service per process. Enforce is flipped on by the
owner only after a MOD-internal dial path exists (tracker
12-01.MOD-ONLY-INGRESS-INTERNAL-DIAL); in enforce mode everything below
applies unchanged.

Existing deployed stacks keep running; in enforce mode the refusal applies at
the next definition PUT / deploy. Pure functions, no router imports (import-safe).
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

PLATFORM_TENANT_ID = 1
SETTING_KEY = "stacks.allow_host_ports"
MODE_KEY = "stacks.host_ports_enforce"
MODE_OBSERVE = "observe"
MODE_ENFORCE = "enforce"

HOST_PORTS_ACK_SCOPE = "host_ports"
ADMIN_ONLY_ACK_SCOPE = "admin_only"

REFUSAL_SENTENCE = (
    "Stacks cannot publish host ports; promote the stack to an App instead, "
    "or ask a platform admin for an exception")
WARNING_TEXT = ("STACK PUBLISHES A HOST PORT: bypasses tenant checks, "
                "identity, logging and failover")

logger = logging.getLogger(__name__)
_WARNED: set = set()  # (tenant, service, publishes) already warned this process


def _publishing_by_xmod(spec: Dict[str, Any]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    top = spec.get("x-mod")
    if not isinstance(top, dict):
        return out
    for entry in (top.get("host_ports") or []):
        if not isinstance(entry, dict):
            continue
        svc = entry.get("service")
        if not isinstance(svc, str) or not svc:
            continue
        out.setdefault(svc, []).append(
            f"{entry.get('host')}:{entry.get('target')}")
    return out


def publishing_services(spec: Optional[Dict[str, Any]]) -> Dict[str, List[str]]:
    """{service: [what it publishes]} for every service that would publish a
    host port. A service-level `ports:` mapping only counts when the spec has
    no top-level `x-mod.ports` (once `x-mod.ports` exists the renderer strips
    per-service `ports:`, so they never reach the host)."""
    if not isinstance(spec, dict):
        return {}
    out = _publishing_by_xmod(spec)
    top = spec.get("x-mod")
    stripped = isinstance(top, dict) and "ports" in top
    services = spec.get("services")
    if not stripped and isinstance(services, dict):
        for name, svc in services.items():
            if not isinstance(svc, dict):
                continue
            ports = svc.get("ports")
            if not isinstance(ports, list) or not ports:
                continue
            for p in ports:
                out.setdefault(str(name), []).append(
                    str(p if not isinstance(p, dict)
                        else f"{p.get('published', 'any')}:{p.get('target')}"))
    return out


def service_publishes_host_port(spec: Optional[Dict[str, Any]],
                                service: str) -> bool:
    return service in publishing_services(spec)


def _acknowledged(svc: Any, scope: str = ADMIN_ONLY_ACK_SCOPE) -> bool:
    """Does this service carry a platform-admin acknowledgement that covers
    `scope`?

    FIX-REVIEW-HOSTPORT-GRANTS-113 (finding 9): the marker is per-construct.
    `POST /{stack_id}/acknowledge-host-access` writes `x-mod.admin_ack.scope`
    — `host_ports` when the service publishes a host port, `admin_only` when
    it only uses the admin-only compose keys (`devices`, `group_add`, ...),
    both when it does both. So an acknowledgement for `devices` no longer
    doubles as the host-port exception: an ack that names a scope covers
    exactly that scope (or list of scopes). A marker that names NO scope is
    the pre-1.1.3 shape — it predates the split and still covers every
    host-access construct, so existing stored stacks keep working.
    """
    if not isinstance(svc, dict):
        return False
    xmod = svc.get("x-mod")
    ack = xmod.get("admin_ack") if isinstance(xmod, dict) else None
    if not (isinstance(ack, dict) and ack.get("by_user_id")):
        return False
    marked = ack.get("scope")
    if marked is None:
        return True
    if isinstance(marked, (list, tuple, set, frozenset)):
        return scope in marked
    return marked == scope


def allow_host_ports_setting(db=None) -> bool:
    """The platform setting (default false). A read failure means 'not allowed'
    — a broken setting must never open the door."""
    try:
        from services.platform_settings import get_setting
        return bool(get_setting(SETTING_KEY, db=db))
    except Exception:  # noqa: BLE001
        return False


def enforce_mode(db=None) -> bool:
    """True only when the setting is exactly 'enforce'. Default (and any read
    failure) is observe: refusing by accident would break embedded-worker
    stack reachability, which is the worse failure."""
    try:
        from services.platform_settings import get_setting
        return str(get_setting(MODE_KEY, db=db)).strip().lower() == MODE_ENFORCE
    except Exception:  # noqa: BLE001
        return False


def _warn_once(tenant_id, name, what) -> None:
    key = (tenant_id, name, tuple(what))
    if key in _WARNED:
        return
    _WARNED.add(key)
    logger.warning("%s (service %r, tenant %s)", WARNING_TEXT, name, tenant_id)


def unapproved_publishers(spec, *, tenant_id, db=None,
                          ack_trusted: bool = True) -> List[str]:
    """Services that publish a host port WITHOUT a valid exception. Empty
    list = the spec is fine. `ack_trusted` False (a non-admin author's fresh
    input) means no acknowledgement can count."""
    pubs = publishing_services(spec)
    if not pubs:
        return []
    if not enforce_mode(db=db):
        for name in sorted(pubs):
            _warn_once(tenant_id, name, pubs[name])
        return []
    platform_owned = tenant_id is not None and tenant_id == PLATFORM_TENANT_ID
    door_open = platform_owned or allow_host_ports_setting(db=db)
    services = (spec.get("services") or {}) if isinstance(spec, dict) else {}
    bad = []
    for name in sorted(pubs):
        if door_open and ack_trusted and _acknowledged(
                services.get(name), scope=HOST_PORTS_ACK_SCOPE):
            logger.warning("%s (service %r, tenant %s)", WARNING_TEXT, name,
                           tenant_id)
            continue
        bad.append(name)
    return bad


def refusal_detail(bad: List[str]) -> str:
    names = ", ".join(repr(n) for n in bad)
    return f"service {names}: {REFUSAL_SENTENCE}."
