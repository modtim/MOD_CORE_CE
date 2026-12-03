"""Tests for the Python X-Mod-Assertion verifier (12-01.ASSERTION-VERIFY-LIB-PY).

Fixtures are REAL assertions: minted by the repo's own mint_app_assertion /
_mint_assertion (CORE/SDK/assertion-verify-py/tools/mint_assertion_fixture_113.py,
run through the harness pyexec verb on a throwaway test keypair) together with
the JWKS the platform publishes (utils/build_task_token.jwks_document). Run
from CORE/API (the harness pytest verb):
  pytest ../SDK/assertion-verify-py/tests/test_assertion_verify_113.py
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mod_assertion_verify import (
    ModAssertionError,
    ModAssertionVerifier,
    mod_logout_path,
    MOD_ASSERTION_TYP,
    MOD_ASSERTION_ISS,
)

FIXTURE = json.loads((Path(__file__).resolve().parents[2]
                      / "assertion-verify-shared" / "fixtures" / "assertion-fixture.json").read_text())


def _verifier(kind, id_, tenant_id, **kw):
    return ModAssertionVerifier(kind=kind, id_=id_, tenant_id=tenant_id,
                                jwks=FIXTURE["jwks"], **kw)


def _minted_now():
    return FIXTURE["minted_at"]


def _code(token, **kw):
    v = _verifier(**kw)
    try:
        v.verify(token)
        return "ok"
    except ModAssertionError as exc:
        return exc.code


def test_valid_app_assertion_verifies():
    claims = _verifier("app", 7, 1).verify(FIXTURE["assertions"]["valid_app"])
    assert claims["sub"] == "kc-sub-test-1"
    assert claims["tenant_id"] == 1
    assert claims["app_id"] == 7
    assert claims["user_type"] == "member"
    assert isinstance(claims["groups"], list)
    assert len(claims["groups"]) <= 64
    assert all(isinstance(g, str) and 0 < len(g) <= 128 for g in claims["groups"])
    assert all(not g.startswith("/") for g in claims["groups"])


def test_valid_stack_assertion_verifies():
    claims = _verifier("stack", 9, 1).verify(FIXTURE["assertions"]["valid_stack"])
    assert claims["stack_id"] == 9


def test_app_assertion_never_verifies_as_stack():
    assert _code(FIXTURE["assertions"]["valid_app"], kind="stack", id_=9, tenant_id=1) == "assertion_aud_mismatch"
    assert _code(FIXTURE["assertions"]["valid_stack"], kind="app", id_=7, tenant_id=1) == "assertion_aud_mismatch"


def test_wrong_tenant_rejected():
    assert _code(FIXTURE["assertions"]["wrong_tenant"], kind="app", id_=7, tenant_id=2,
                 now=lambda: FIXTURE["minted_at"]) == "assertion_invalid"


def test_expired_rejected():
    assert _code(FIXTURE["assertions"]["expired"], kind="app", id_=7, tenant_id=1) == "assertion_expired"


def test_over_long_lifetime_rejected():
    assert _code(FIXTURE["assertions"]["long_lived"], kind="app", id_=7, tenant_id=1,
                 now=lambda: FIXTURE["minted_at"]) == "assertion_invalid"


def test_foreign_key_rejected_never_fallback():
    assert _code(FIXTURE["assertions"]["foreign_key"], kind="app", id_=7, tenant_id=1) == "assertion_invalid"


def test_tampered_signature_rejected():
    assert _code(FIXTURE["assertions"]["tampered"], kind="app", id_=7, tenant_id=1) == "assertion_invalid"


def test_iss_typ_constants_match_platform():
    assert MOD_ASSERTION_ISS == "mod-forward-auth"
    assert MOD_ASSERTION_TYP == "mod-app-assertion-v1"


def test_logout_path_helper():
    assert mod_logout_path() == "/_mod/auth/logout"
    assert mod_logout_path("https://app.example.com/") == "https://app.example.com/_mod/auth/logout"


def test_replay_cache_rejects_same_jti():
    v = _verifier("app", 7, 1)
    v.verify(FIXTURE["assertions"]["valid_app"])
    with pytest.raises(ModAssertionError) as exc:
        v.verify(FIXTURE["assertions"]["valid_app"])
    assert exc.value.code == "assertion_invalid"


def test_jwks_ttl_cache_fetcher_used_once():
    calls = {"n": 0}

    def fetch(url: str):
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("jwks down")
        return FIXTURE["jwks"]

    v = ModAssertionVerifier(kind="app", id_=7, tenant_id=1,
                             jwks_url="https://api.example.invalid/v1/.well-known/jwks.json",
                             fetch_jwks=fetch)
    claims = v.verify(FIXTURE["assertions"]["valid_app"])
    assert claims["sub"] == "kc-sub-test-1"
    assert calls["n"] == 1


def test_jwks_unavailable_is_its_own_code():
    def down(url: str):
        raise RuntimeError("jwks down")

    v = ModAssertionVerifier(kind="app", id_=7, tenant_id=1,
                             jwks_url="https://api.example.invalid/v1/.well-known/jwks.json",
                             fetch_jwks=down)
    with pytest.raises(ModAssertionError) as exc:
        v.verify(FIXTURE["assertions"]["valid_app"])
    assert exc.value.code == "jwks_unavailable"


def test_jwk_derivation_matches_platform_kid():
    """jwk_for_pem's kid round-trips: a token minted with that key verifies
    against the JWK this builder derives from the PUBLIC half only."""
    import time
    from jose import jwt as jose_jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    from mod_assertion_verify.verify import jwk_for_pem
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv = key.private_bytes(serialization.Encoding.PEM,
                             serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())
    pub = key.public_key().public_bytes(serialization.Encoding.PEM,
                                        serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    jwk = jwk_for_pem(pub)
    assert set(jwk) == {"kty", "kid", "alg", "use", "n", "e"}
    assert jwk["kid"].startswith("mod-mgr-") and len(jwk["kid"]) == len(FIXTURE["jwks"]["keys"][0]["kid"])
    now = int(time.time())
    token = jose_jwt.encode(
        {"iss": MOD_ASSERTION_ISS, "typ": MOD_ASSERTION_TYP, "aud": "app:7",
         "sub": "kc-sub-test-1", "app_id": 7, "tenant_id": 1, "user_type": "member",
         "groups": ["g1"], "iat": now, "exp": now + 120, "jti": "roundtrip-1"},
        priv, algorithm="RS256", headers={"kid": jwk["kid"]})
    v = ModAssertionVerifier(kind="app", id_=7, tenant_id=1, jwks={"keys": [jwk]})
    claims = v.verify(token)
    assert claims["sub"] == "kc-sub-test-1"
