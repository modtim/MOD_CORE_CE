"""MOD X-Mod-Assertion verifier (Python twin of the TypeScript package).

Mirrors the platform's own checks (CORE/API/services/app_forward_auth.py
verify_app_assertion / verify_stack_assertion) for a receiver that holds only
the public half: RS256 against the platform JWKS (GET /v1/.well-known/jwks.json),
the same claim pins, groups as bare-name strings, the /_mod/auth/logout seam.
Pure: no env reads, no DB, no logging of token material.
"""
from __future__ import annotations

from .verify import (
    ModAssertionError,
    ModAssertionVerifier,
    mod_logout_path,
    mod_login_path,
    MOD_ASSERTION_ISS,
    MOD_ASSERTION_TYP,
    MOD_ASSERTION_MAX_LIFETIME_S,
    MOD_AUTH_PATH,
    MOD_LOGOUT_PATH,
)

__all__ = [
    "ModAssertionError",
    "ModAssertionVerifier",
    "mod_logout_path",
    "mod_login_path",
    "MOD_ASSERTION_ISS",
    "MOD_ASSERTION_TYP",
    "MOD_ASSERTION_MAX_LIFETIME_S",
    "MOD_AUTH_PATH",
    "MOD_LOGOUT_PATH",
]
