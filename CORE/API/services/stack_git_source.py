"""GIT-BROKER-SOURCE-NET-1128 — source classification for every broker call
(owner Tim 11-28 Q5 A: harden against a stolen stack identity token used from
outside the stack network).

The API cannot know a stack's own docker network range (models.py has no
subnet column for a persistent stack; docker assigns the rest on the worker
host — see the brief's FACTS block). What CAN be expressed from data the API
holds, and what this module computes:

  * ``via_edge``  — the TCP peer falls inside the trusted-proxy ranges
    (services/client_ip.trusted_proxy_networks): the call arrived through
    the nginx edge. An in-stack worker calls ``api:80`` directly and never
    looks like this.
  * the resolved address (services/client_ip.resolve_client_ip — the peer
    itself when the peer is untrusted, so a spoofed X-Forwarded-For from
    inside the network can never change the class) is a PUBLIC (global)
    address — a token carried to the internet.
  * the resolved address falls inside an admin-listed CIDR set
    (platform setting ``stacks.git.allowed_source_cidrs``).

Class (``cls``): ``edge`` when via_edge; else ``public`` when the address
is global; else ``stack`` when the allowed-CIDR set is empty (the default:
"we cannot tell, do not pretend to") or the address is inside it; else
``other``. An invalid or missing address is ``other`` — the module NEVER
raises and NEVER trusts a header from an untrusted peer.

``source_decision`` is the setting-controlled refusal
(``stacks.git.source_check``: off|audit|enforce, DEFAULT ``audit``):
off and audit NEVER refuse (audit still records the class); enforce allows
ONLY ``cls == "stack"``. A refusal at the route is 403
``source_not_allowed`` with ONE audit row, checked BEFORE any token or
credential work.

Privacy: the audit row carries the class and an ``ip_prefix`` (/24 for v4,
/48 for v6) — NEVER the full address.

FX.106 p3a (10-07) circular-import rule: services/platform_settings.py
imports audit, which imports services/client_ip.py — so THIS module imports
``services.client_ip`` and platform_settings LAZILY, inside functions, never
at module level (the same fix that keeps client_ip itself importable).
"""
from __future__ import annotations

import ipaddress
import logging
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

SOURCE_CHECK_KEY = "stacks.git.source_check"
ALLOWED_CIDRS_KEY = "stacks.git.allowed_source_cidrs"

SOURCE_CLASSES = ("stack", "edge", "public", "other")


def _reset_source_cache() -> None:
    """Drop the 5 s parsed-CIDR cache (tests and apply paths use this;
    a settings change otherwise takes effect within the TTL, like the
    trusted-proxy cache in services/client_ip.py)."""
    global _allowed_cache
    _allowed_cache = None


_allowed_cache: "tuple | None" = None  # (monotonic, nets)
_ALLOWED_CACHE_TTL = 5.0


def _allowed_networks(db=None) -> List[Any]:
    """Parsed ``stacks.git.allowed_source_cidrs`` (TTL-cached 5 s). An
    unparseable entry is skipped, never fatal; a settings read failure
    yields the empty set (= cannot tell = default stack class)."""
    global _allowed_cache
    now = time.monotonic()
    if _allowed_cache is not None and now - _allowed_cache[0] < _ALLOWED_CACHE_TTL:
        return _allowed_cache[1]
    from services import platform_settings as ps  # lazy: FX.106 cycle
    raw: List[str] = []
    try:
        value = ps.get_setting(ALLOWED_CIDRS_KEY, db=db)
        if isinstance(value, (list, tuple)):
            raw = [v for v in value if isinstance(v, str)]
    except Exception:  # noqa: BLE001 — a settings outage must not 500
        raw = []
    nets: List[Any] = []
    for item in raw:
        try:
            net = ipaddress.ip_network(item.strip(), strict=False)
        except ValueError:
            logger.warning("stack_git_source: ignoring invalid CIDR %r", item)
            continue
        if net not in nets:
            nets.append(net)
    _allowed_cache = (now, nets)
    return nets


def ip_prefix(ip: Optional[str]) -> Optional[str]:
    """The audit-safe prefix of an address: /24 for IPv4, /48 for IPv6.
    -> str like ``198.51.100.0/24`` (a /24 around the address); None for a
    missing/invalid address. The full address NEVER enters an audit row."""
    if not ip:
        return None
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    mask = 24 if addr.version == 4 else 48
    net = ipaddress.ip_network(f"{ip}/{mask}", strict=False)
    return f"{net.network_address}/{net.prefixlen}"


def classify_source(request, db=None) -> Dict[str, Any]:
    """-> {cls, ip, via_edge, in_allowed}. Never raises.

    ``ip`` is resolve_client_ip's answer (the peer itself when the peer is
    not a trusted proxy — every forwarded header is ignored outright, so a
    private peer cannot forge a public hop and change the class). ``via_edge``
    is the TCP peer falling inside trusted_proxy_networks().
    """
    from services import client_ip as cip  # lazy: FX.106 cycle
    peer = getattr(getattr(request, "client", None), "host", None)
    via_edge = False
    try:
        nets = cip.trusted_proxy_networks()
        via_edge = bool(peer) and cip.is_trusted_peer(peer, nets)
    except Exception:  # noqa: BLE001 — trust-list read failure = not edge
        via_edge = False
    ip: Optional[str] = None
    try:
        ip = cip.resolve_client_ip(request)
    except Exception:  # noqa: BLE001 — never raise at a route
        ip = None
    addr = None
    if ip:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            addr = None
    in_allowed = False
    if addr is not None:
        allowed_nets = _allowed_networks(db)
        in_allowed = any(addr in net for net in allowed_nets)
        if via_edge:
            cls = "edge"
        elif addr.is_global:
            cls = "public"
        elif not allowed_nets or in_allowed:
            cls = "stack"
        else:
            cls = "other"
    else:
        cls = "other"
    return {"cls": cls, "ip": ip, "via_edge": via_edge,
            "in_allowed": in_allowed}


def public_base_url(request, db=None, base_url=None) -> str:
    """FIX-GIT-BROKER-REVIEW-A2-1128 (M-7): the origin the git token mint
    hands back in its ``url`` — NEVER the raw Host header of the request.

    Order (fail-closed, most-authoritative first):
      1. ``stacks.git.public_base_url`` when set (validated origin, no
         trailing slash) — an admin's explicit answer wins.
      2. behind a TRUSTED edge (``via_edge``: the TCP peer falls inside
         the trusted-proxy ranges, so the forwarded headers come from the
         proxy in front of the API, not from the client) use the
         forwarded public host (``x-forwarded-host`` +
         ``x-forwarded-proto``, host pinned to a bare host[:port] and
         proto to http/https only).
      3. the LOCAL base derived from the ASIO scope's own server (scheme +
         server host[:port]) — starlette's ``request.base_url`` is NOT used
         because starlette 0.41.x builds it from the request's Host HEADER
         when one is present, so it is attacker-controllable; the empty
         string when even the scope server is unusable (the route then
         returns a path-only url).

    A hostile Host / x-forwarded-host from an UNTRUSTED peer never reaches
    the answer: step 2 requires via_edge, and any garbage falls through to
    the scope-derived local base. Never raises."""
    import re
    from services import platform_settings as _ps
    from services import client_ip as cip  # lazy: FX.106 cycle

    try:
        cfg = _ps.get_setting("stacks.git.public_base_url", db=db)
    except Exception:  # noqa: BLE001 — settings read failure = derive
        cfg = ""
    if isinstance(cfg, str) and cfg.strip():
        return cfg.strip().rstrip("/")

    peer = getattr(getattr(request, "client", None), "host", None)
    try:
        via_edge = bool(peer) and cip.is_trusted_peer(
            peer, cip.trusted_proxy_networks())
    except Exception:  # noqa: BLE001 — trust-list read failure = not edge
        via_edge = False
    if via_edge:
        host = (request.headers.get("x-forwarded-host") or "").strip()
        proto = (request.headers.get("x-forwarded-proto") or "").strip().lower()
        if (re.fullmatch(r"[A-Za-z0-9.-]+(:[0-9]{1,5})?", host)
                and proto in ("http", "https")):
            return f"{proto}://{host}".rstrip("/")

    # the LOCAL base: the scope's own server, never the Host header.
    scope = getattr(request, "scope", None) or {}
    scheme = str(scope.get("scheme") or "http").lower()
    if scheme not in ("http", "https"):
        scheme = "http"
    server = scope.get("server")
    host, port = "", None
    try:
        if isinstance(server, (tuple, list)) and len(server) == 2:
            host, port = str(server[0]), server[1]
    except Exception:  # noqa: BLE001 — unusable server = empty base
        host, port = "", None
    if not host or not re.fullmatch(r"[A-Za-z0-9.-]+", host):
        return ""
    default_port = {"http": 80, "https": 443}[scheme]
    if isinstance(port, int) and port not in (default_port, 0):
        return f"{scheme}://{host}:{port}".rstrip("/")
    return f"{scheme}://{host}".rstrip("/")


def source_decision(request, db=None) -> "tuple[bool, Dict[str, Any]]":
    """-> (allowed, source) for the two settings (C11/C12 wording: circuit
    breakers, never a product cap):

    * ``off``   -> (True, source) — the breaker is off; the class is still
      resolved cheaply (no allowed-CIDR lookup) so the audit row keeps a
      class, but nothing is refused.
    * ``audit`` (DEFAULT) -> (True, source) — observe only.
    * ``enforce`` -> allowed ONLY when ``cls == "stack"``; the route then
      answers 403 source_not_allowed with ONE audit row.

    A settings read failure falls back to ``audit`` (never a silent enforce,
    never a crash)."""
    mode = "audit"
    try:
        from services import platform_settings as ps  # lazy: FX.106 cycle
        value = ps.get_setting(SOURCE_CHECK_KEY, db=db)
        if value in ("off", "audit", "enforce"):
            mode = value
    except Exception:  # noqa: BLE001 — default audit keeps the route live
        mode = "audit"
    if mode == "off":
        return (True, _classify(request, db, check_allowed=False))
    source = classify_source(request, db=db)
    return (mode != "enforce" or source["cls"] == "stack", source)


def _classify(request, db=None, *, check_allowed: bool = True) -> Dict[str, Any]:
    """classify_source without the allowed-CIDR lookup (the cheap shape
    ``off`` uses); the class then follows edge/public/stack semantics with
    an empty allowed set."""
    from services import client_ip as cip  # lazy: FX.106 cycle
    peer = getattr(getattr(request, "client", None), "host", None)
    via_edge = False
    try:
        via_edge = bool(peer) and cip.is_trusted_peer(
            peer, cip.trusted_proxy_networks())
    except Exception:  # noqa: BLE001
        via_edge = False
    try:
        ip = cip.resolve_client_ip(request)
    except Exception:  # noqa: BLE001
        ip = None
    addr = None
    if ip:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            addr = None
    if addr is not None:
        if via_edge:
            cls = "edge"
        elif addr.is_global:
            cls = "public"
        else:
            cls = "stack"
    else:
        cls = "other"
    return {"cls": cls, "ip": ip, "via_edge": via_edge, "in_allowed": False}
