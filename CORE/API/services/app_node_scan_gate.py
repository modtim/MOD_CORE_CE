"""Run-time image-scan gate for nodes registered by an App (1.1.3 handoff).

Only App-authored nodes are gated (custom_metadata carries the server-stamped
``app_id``). Platform, system and admin-authored nodes are never blocked here.
A node is blocked only when a scan exists and says in-progress, failed,
rejected or critical. When this install has no image scanner (or it cannot
be reached) the node is unscanned: it runs and a warning is logged once.
Shared with paid. Pure functions; no import of services that import this.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)
_WARNED: set = set()
_OK = ("approved", "clean", "high_vulns")
_CRITICAL = ("critical_vulns",)
_PENDING = ("pending_scan", "scanning", "pending")
_FAILED = ("scan_failed", "failed", "rejected")
SCAN_BLOCK_SETTING = "nodes.app_scan_block_on_critical"
# Detail prefixes meaning the scanner itself was unreachable (not a verdict).
_UNAVAILABLE_PREFIXES = ("harbor client init", "harbor scan timeout")


def is_app_authored(node_def: Any) -> bool:
    from services.app_key_scope import node_app_owner
    return node_app_owner(node_def) is not None


def scanner_unavailable(detail: Optional[str]) -> bool:
    return (detail or "").strip().lower().startswith(_UNAVAILABLE_PREFIXES)


def _block_on_critical(db: Any, tenant_id: Optional[int]) -> bool:
    try:
        from services import platform_settings
        return bool(platform_settings.get_setting(
            SCAN_BLOCK_SETTING, db=db, tenant_id=tenant_id))
    except Exception:  # noqa: BLE001 - unreadable setting -> safe default
        return True


def scanner_configured(db: Any) -> bool:
    """True when this install has an image scanner it could reach. A build
    without the registry client has no scanner."""
    try:
        from utils.tenant_harbor_client import tenant_harbor_enabled
        return bool(tenant_harbor_enabled(db))
    except Exception:  # noqa: BLE001 - no client / unreadable -> no scanner
        return False


def _warn_unscanned(node_def: Any) -> None:
    key = getattr(node_def, "id", None) or getattr(node_def, "name", None)
    if key in _WARNED:
        return
    _WARNED.add(key)
    logger.warning(
        "APP NODE IMAGE NOT SCANNED: no image scanner is configured "
        "(node=%s id=%s)", getattr(node_def, "name", None),
        getattr(node_def, "id", None))


def scan_block_reason(db: Any, node_def: Any) -> Optional[str]:
    """Plain sentence when this node must not run, else None."""
    if node_def is None or not is_app_authored(node_def):
        return None
    status = str(getattr(node_def, "scan_status", "") or "").lower()
    name = getattr(node_def, "name", None) or "this node"
    if status in _OK or not status:
        return None
    fix = " Publish a new image digest to trigger a new scan."
    if status in _CRITICAL:
        if not _block_on_critical(db, getattr(node_def, "tenant_id", None)):
            return None
        return (f"Node '{name}' cannot run: image scan failed, it has "
                "critical vulnerabilities." + fix)
    if status in _FAILED:
        return f"Node '{name}' cannot run: image scan failed." + fix
    if status in _PENDING:
        res = getattr(node_def, "scan_result", None)
        down = isinstance(res, dict) and bool(res.get("scanner_unavailable"))
        if not scanner_configured(db) or down:
            _warn_unscanned(node_def)
            return None
        return (f"Node '{name}' cannot run yet: image scan pending. "
                "Try again when the scan finishes.")
    return f"Node '{name}' cannot run: image scan {status}." + fix
