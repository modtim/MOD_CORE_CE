# PAID-ONLY-STUB: internal-dial
"""Community Edition stub: the internal dial is a paid feature.

The internal dial (MOD reaching a stack service through a worker agent, with no published host
port) is not part of this edition. This module exists so the shared stack-call and routing code
imports cleanly; every function reports "not available" and NEVER routes a call. Stack calls keep
using the host-port and mesh-relay paths exactly as before. Nothing here reads a setting, a key or
the network.
"""
from __future__ import annotations

from typing import Optional

PAID_FEATURE_MESSAGE = ("The internal dial is a paid feature and is not available in this edition. "
                        "Stack calls use the published host port or the mesh relay.")
CE_ALLOWED_MODES = ("off",)


def internal_dial_mode(db=None) -> str:
    """Always `off` in this edition."""
    return "off"


def agent_endpoint(stack, db) -> Optional[dict]:
    """No worker agent path in this edition."""
    return None


def agent_call(stack, service, port, method, path, db=None):
    """Never routes through a worker agent in this edition."""
    return None


def build_agent_claim(stack, service, port, method: str, path: str, db=None, now=None):
    return None


def claim_headers(claim, method: str, path: str) -> dict:
    return {}


def path_ok(path) -> bool:
    return False
