"""12-03.APPS-MULTI-SERVICE-ROUTES PART 1/3 [V:1.1.4] — the route table.

One App can serve SEVERAL services of its stack, split by PATH PREFIX:

    [{"path_prefix": "/",   "service": "web", "port": 3000},
     {"path_prefix": "/api", "service": "api", "port": 8000}]

This module is PURE (no DB, no settings, no I/O): it only normalises and
validates the shape stored in ``apps.routes`` (JSONB, migration
20261204a_app_routes.py). The gateway/routing leg (PART 2) and the Register-
app form leg (PART 3) read the list produced here.

Back-compatibility rule (the reason the column is nullable):
  * ``routes`` NULL or [] ⇒ the legacy single route: ``stack_service`` /
    ``stack_port`` served at ``/``. Existing rows keep working untouched.
  * ``routes`` non-empty ⇒ that list IS the app's route table; it must carry
    exactly one ``/`` entry (the app's root).
  * an external-url App has no stack services, so it has no routes.

Prefix matching is LONGEST-FIRST, never array order, so a stored list may be
in any order. There is NO cap on the number of routes (CE has no quantity
caps).
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

# path_prefix charset: path characters only — no query/fragment, no wildcard,
# no backslash, no whitespace, no percent (a percent would let someone smuggle
# a '..' past the literal check).
_PREFIX_RE = re.compile(r"^[A-Za-z0-9._~/-]+$")

MIN_PORT = 1
MAX_PORT = 65535


def normalize_routes(app_like: Any) -> List[Dict[str, Any]]:
    """The App's effective route table, in the canonical shape.

    Prefers ``app.routes`` when it is a non-empty list; otherwise derives the
    single ``/`` route from the legacy ``stack_service`` / ``stack_port``
    columns; otherwise returns ``[]`` (external-url apps, and stack-service
    rows whose service/port are not both set, have no routes to route).

    Never mutates the app; never touches the DB.
    """
    if app_like is None:
        return []
    if getattr(app_like, "target_kind", None) == "external-url":
        return []

    raw = getattr(app_like, "routes", None)
    if isinstance(raw, list) and raw:
        out: List[Dict[str, Any]] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            out.append(
                {
                    "path_prefix": entry.get("path_prefix"),
                    "service": entry.get("service"),
                    "port": entry.get("port"),
                }
            )
        return out

    service = getattr(app_like, "stack_service", None)
    port = getattr(app_like, "stack_port", None)
    if service and port is not None:
        return [{"path_prefix": "/", "service": service, "port": port}]
    return []


def validate_path_prefix(prefix: Any, seen: Optional[List[str]] = None) -> List[str]:
    """The path_prefix rules, in ONE place.

    Shared by ``validate_routes`` (the stored ``apps.routes`` table) and by
    the Caddy renderer (services/app_routing.render_app_site, 12-03.APPS-ROUTES
    PART 2/3), which re-validates every prefix before interpolating it into a
    ``handle <prefix>/*`` matcher: nothing unvalidated ever reaches a Caddy
    config (fail closed, same philosophy as the client-header-strip ValueError).

    ``seen`` is the caller's list of prefixes already accepted (the duplicate
    rule); the prefix is appended when it is not already there.
    """
    if not isinstance(prefix, str) or not prefix:
        return ["path_prefix is required"]
    if not prefix.startswith("/"):
        return [f"path_prefix {prefix!r} must start with '/'"]

    problems: List[str] = []
    if not _PREFIX_RE.match(prefix):
        problems.append(
            f"path_prefix {prefix!r} uses characters outside "
            "A-Z a-z 0-9 . _ ~ / -"
        )
    if "//" in prefix:
        problems.append(f"path_prefix {prefix!r} contains '//'")
    if ".." in prefix:
        problems.append(f"path_prefix {prefix!r} contains '..'")
    if len(prefix) > 1 and prefix.endswith("/"):
        problems.append(
            f"path_prefix {prefix!r} must not end with '/' "
            "(only the root route '/' has no suffix)"
        )
    if seen is not None:
        if prefix in seen:
            problems.append(f"duplicate path_prefix {prefix!r}")
        else:
            seen.append(prefix)
    return problems


def validate_routes(routes: Any, services: Optional[dict] = None) -> List[str]:
    """Problems with a route table, as human-readable strings (empty = OK).

    ``services`` is the stack compose's service map (or None when the caller
    does not have it): when given, every route's ``service`` must be a key of
    it — the same check 12-03.APPS-VALIDATE-STACK-SERVICE does for the single
    legacy service, so a wrong service name is rejected at save time instead
    of failing when the app is opened.

    An empty/None ``routes`` is VALID: it means "use the legacy single route".
    """
    if routes is None:
        return []
    if not isinstance(routes, list):
        return ["routes must be a list of {path_prefix, service, port} objects"]
    if not routes:
        return []

    problems: List[str] = []
    seen_prefixes: List[str] = []

    for idx, entry in enumerate(routes):
        where = f"route {idx + 1}"
        if not isinstance(entry, dict):
            problems.append(f"{where}: must be an object with path_prefix/service/port")
            continue

        prefix = entry.get("path_prefix")
        service = entry.get("service")
        port = entry.get("port")

        problems.extend(
            f"{where}: {p}"
            for p in validate_path_prefix(prefix, seen_prefixes))

        if not isinstance(service, str) or not service.strip():
            problems.append(f"{where}: service is required")
        elif services is not None and service not in services:
            known = ", ".join(sorted(str(k) for k in services)) or "(none)"
            problems.append(
                f"{where}: service {service!r} is not a service of this stack "
                f"(known: {known})"
            )

        if isinstance(port, bool) or not isinstance(port, int):
            problems.append(f"{where}: port must be a whole number")
        elif not (MIN_PORT <= port <= MAX_PORT):
            problems.append(
                f"{where}: port {port} is outside {MIN_PORT}..{MAX_PORT}"
            )

    roots = [p for p in seen_prefixes if p == "/"]
    if len(roots) != 1:
        problems.append(
            "exactly one route with path_prefix '/' is required "
            f"(found {len(roots)})"
        )
    return problems
