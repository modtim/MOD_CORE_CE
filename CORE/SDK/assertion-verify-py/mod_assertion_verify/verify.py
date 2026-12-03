"""X-Mod-Assertion verification for MOD app/stack hosts (12-01.ASSERTION-VERIFY-LIB-PY).

Same contract as the platform verifier (CORE/API/services/app_forward_auth.py
verify_app_assertion / verify_stack_assertion), for a receiver that holds only
the public half: RS256, kid resolved against the platform JWKS (GET
/v1/.well-known/jwks.json, cached with a TTL), iss "mod-forward-auth", payload
claim typ "mod-app-assertion-v1", aud pinned per kind ("app:<id>" /
"stack:<id>"), the kind id claim (app_id / stack_id) pinned, tenant_id pinned
to the row the CALLER resolved (never read from the token to decide a tenant),
exp/iat with a 300 s max lifetime, one-time jti (replay cache), groups as
bare-name strings (max 64 entries of 128 chars), token <=8192 chars.

Stable codes match the platform's AppAssertionError: assertion_invalid /
assertion_aud_mismatch / assertion_typ_mismatch / assertion_expired, plus
jwks_unavailable for a JWKS that cannot be fetched. Nothing about a token is
ever logged.
"""
from __future__ import annotations

import base64
import hashlib
import threading
import time
from typing import Any, Dict, List, Optional

from jose import jwt as jose_jwt
from jose.exceptions import (ExpiredSignatureError, JWTError,
                             JWTClaimsError)

MOD_ASSERTION_ISS = "mod-forward-auth"
MOD_ASSERTION_TYP = "mod-app-assertion-v1"
MOD_ASSERTION_MAX_LIFETIME_S = 300
MOD_ASSERTION_SKEW_S = 30
MOD_ASSERTION_MAX_CHARS = 8192
MOD_ASSERTION_MAX_GROUPS = 64
MOD_ASSERTION_MAX_GROUP_CHARS = 128
MOD_ASSERTION_JWKS_TTL_S = 300
MOD_ASSERTION_REPLAY_MAX = 10000
MOD_ASSERTION_REPLAY_WINDOW_S = 300
MOD_AUTH_PATH = "/_mod/auth"
MOD_LOGOUT_PATH = f"{MOD_AUTH_PATH}/logout"
MOD_USER_TYPES = ("member", "external", "unlinked")


class ModAssertionError(Exception):
    """Stable-coded rejection; the code is safe to log, the token is not."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def mod_logout_path(origin: Optional[str] = None) -> str:
    """The app/stack host's own logout seam (clears the session, 302s to end-session)."""
    if not origin:
        return MOD_LOGOUT_PATH
    return f"{origin.rstrip('/')}{MOD_LOGOUT_PATH}"


def mod_login_path(origin: Optional[str] = None) -> str:
    if not origin:
        return f"{MOD_AUTH_PATH}/login"
    return f"{origin.rstrip('/')}{MOD_AUTH_PATH}/login"


def _b64url_int(value: int) -> str:
    length = (value.bit_length() + 7) // 8
    return base64.urlsafe_b64encode(value.to_bytes(length, "big")).decode().rstrip("=")


def jwk_for_pem(pem: str) -> Dict[str, str]:
    """The published JWK for a PEM public key: EXACTLY {kty,kid,alg,use,n,e}.

    Same kid derivation the platform publishes (utils/build_task_token._kid:
    "mod-mgr-" + first 8 hex of sha256 over the DER SPKI bytes), so a receiver
    that only holds the public half resolves the same kid."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    key = serialization.load_pem_public_key(pem.encode("utf-8"))
    numbers = key.public_numbers()
    der = key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    return {
        "kty": "RSA",
        "kid": "mod-mgr-" + hashlib.sha256(der).hexdigest()[:8],
        "alg": "RS256",
        "use": "sig",
        "n": _b64url_int(numbers.n),
        "e": _b64url_int(numbers.e),
    }


class ModAssertionVerifier:
    """Verify X-Mod-Assertion tokens for ONE kind+id+tenant pin.

    `jwks` is the document the platform publishes (or `fetch_jwks(jwks_url)`
    returns it); `tenant_id` MUST come from the DB row the caller resolved.
    """

    def __init__(self, *, kind: str, id_: int, tenant_id: int,
                 jwks: Optional[Dict[str, Any]] = None,
                 jwks_url: Optional[str] = None,
                 fetch_jwks=None, check_replay: bool = True,
                 now=None):
        if kind not in ("app", "stack"):
            raise ValueError("kind must be 'app' or 'stack'")
        self._kind = kind
        self._id = int(id_)
        self._aud = f"{kind}:{int(id_)}"
        self._id_claim = "app_id" if kind == "app" else "stack_id"
        self._tenant_id = int(tenant_id)
        self._jwks = jwks
        self._jwks_url = jwks_url
        self._fetch = fetch_jwks
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._seen: Dict[str, int] = {}
        self._lock = threading.Lock()
        self._check_replay = check_replay
        self._now = now

    def _key_for(self, kid: Optional[str]) -> Optional[Dict[str, Any]]:
        doc = self._jwks
        if doc is None and self._jwks_url and self._fetch:
            hit = self._cache.get(self._jwks_url)
            if hit and time.time() - hit["at"] < MOD_ASSERTION_JWKS_TTL_S:
                doc = hit["jwks"]
            else:
                try:
                    fetched = self._fetch(self._jwks_url)
                except Exception:
                    raise ModAssertionError("jwks_unavailable") from None
                if not isinstance(fetched, dict) or not isinstance(fetched.get("keys"), list):
                    raise ModAssertionError("jwks_unavailable")
                doc = fetched
                self._cache[self._jwks_url] = {"at": time.time(), "jwks": fetched}
        if not isinstance(doc, dict) or not isinstance(doc.get("keys"), list):
            return None
        for k in doc["keys"]:
            if not isinstance(k, dict):
                continue
            if k.get("kid") == kid and (k.get("kty") is None or k.get("kty") == "RSA"):
                return k
        return None

    def verify(self, token: Optional[str]) -> Dict[str, Any]:
        """Return the verified claims dict, or raise ModAssertionError."""
        if not token or not isinstance(token, str) or len(token) > MOD_ASSERTION_MAX_CHARS:
            raise ModAssertionError("assertion_invalid")
        try:
            header = jose_jwt.get_unverified_header(token)
        except JWTError:
            raise ModAssertionError("assertion_invalid") from None
        if header.get("alg") != "RS256":
            raise ModAssertionError("assertion_invalid")
        if header.get("typ") not in (None, "JWT"):
            raise ModAssertionError("assertion_typ_mismatch")
        key = self._key_for(header.get("kid"))
        if key is None:
            raise ModAssertionError("assertion_invalid")
        verify_exp = self._now is None
        try:
            claims = jose_jwt.decode(token, key, algorithms=["RS256"],
                                     issuer=MOD_ASSERTION_ISS,
                                     options={"verify_aud": False,
                                              "verify_exp": verify_exp})
        except ExpiredSignatureError:
            raise ModAssertionError("assertion_expired") from None
        except (JWTClaimsError, JWTError):
            raise ModAssertionError("assertion_invalid") from None

        if self._now is not None:
            now_s = int(self._now())
            try:
                if int(claims["exp"]) <= now_s - MOD_ASSERTION_SKEW_S:
                    raise ModAssertionError("assertion_expired")
                if int(claims["iat"]) > now_s + MOD_ASSERTION_SKEW_S:
                    raise ModAssertionError("assertion_invalid")
            except (KeyError, TypeError, ValueError):
                raise ModAssertionError("assertion_invalid") from None

        if claims.get("typ") != MOD_ASSERTION_TYP:
            raise ModAssertionError("assertion_typ_mismatch")
        aud = claims.get("aud")
        aud_ok = aud == self._aud if isinstance(aud, str) else (
            isinstance(aud, list) and self._aud in aud)
        if not aud_ok:
            raise ModAssertionError("assertion_aud_mismatch")
        if not isinstance(claims.get("tenant_id"), int) or claims["tenant_id"] != self._tenant_id:
            raise ModAssertionError("assertion_invalid")
        if not isinstance(claims.get(self._id_claim), int) or claims[self._id_claim] != self._id:
            raise ModAssertionError("assertion_invalid")
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise ModAssertionError("assertion_invalid")
        if claims.get("user_type") not in MOD_USER_TYPES:
            raise ModAssertionError("assertion_invalid")
        try:
            if int(claims["exp"]) - int(claims["iat"]) > MOD_ASSERTION_MAX_LIFETIME_S:
                raise ModAssertionError("assertion_invalid")
        except (KeyError, TypeError, ValueError):
            raise ModAssertionError("assertion_invalid") from None

        groups = claims.get("groups")
        if not isinstance(groups, list):
            raise ModAssertionError("assertion_invalid")
        claims["groups"] = [str(g)[:MOD_ASSERTION_MAX_GROUP_CHARS]
                            for g in groups[:MOD_ASSERTION_MAX_GROUPS]]

        if self._check_replay:
            jti = claims.get("jti")
            if not isinstance(jti, str) or not jti:
                raise ModAssertionError("assertion_invalid")
            now = int(time.time())
            with self._lock:
                self._seen = {j: exp for j, exp in self._seen.items()
                              if exp > now and exp - now <= MOD_ASSERTION_REPLAY_WINDOW_S}
                if jti in self._seen:
                    raise ModAssertionError("assertion_invalid")
                if len(self._seen) >= MOD_ASSERTION_REPLAY_MAX:
                    raise ModAssertionError("assertion_invalid")
                self._seen[jti] = int(claims["exp"])
        return claims
