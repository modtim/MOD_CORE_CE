"""Fixture generator for the X-Mod-Assertion verify libs (12-01.ASSERTION-VERIFY-LIB-113).

Run with the harness pyexec verb (fresh process, /app = CORE/API). Mints REAL
assertions with the repo's own mint_app_assertion / _mint_assertion on a
throwaway test keypair (env-only, never a live key), builds the JWKS the
platform publishes (utils.build_task_token.jwks_document), and prints the
fixture JSON between markers. Nothing secret is printed: the private PEM stays
in this process; only public JWK material and signed tokens go out.
"""
import base64
import hashlib
import json
import time
import types
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization

MARK_A = "===FIXTURE-BEGIN==="
MARK_B = "===FIXTURE-END==="


def _gen_keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption())
    pub = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    return priv, pub


def main():
    priv, pub = _gen_keypair()
    priv2, pub2 = _gen_keypair()  # a foreign key: its kid is never published
    import os
    os.environ["BUILD_TASK_TOKEN_PRIVATE_KEY_B64"] = base64.b64encode(priv).decode()
    os.environ["BUILD_TASK_TOKEN_PUBLIC_KEY_B64"] = base64.b64encode(pub).decode()

    from utils.build_task_token import jwks_document, _kid
    from services.app_forward_auth import mint_app_assertion, _mint_assertion, ASSERTION_ISS, ASSERTION_TYP

    app_stub = types.SimpleNamespace(id=7, tenant_id=1)
    claims = {"sub": "kc-sub-test-1", "email": "t@example.invalid",
              "preferred_username": "t", "groups": ["g1"]}
    long_groups = [f"group-{i}" for i in range(70)] + ["x" * 200]

    valid_app = mint_app_assertion(app=app_stub, user=None, claims=claims,
                                   groups=long_groups, user_type="member")
    valid_stack = _mint_assertion(aud="stack:9", subject_claims={"stack_id": 9},
                                  tenant_id=1, user=None, claims=claims,
                                  groups=["g1"], user_type="member")
    wrong_aud = _mint_assertion(aud="stack:9", subject_claims={"stack_id": 9},
                                tenant_id=1, user=None, claims=claims,
                                groups=["g1"], user_type="member")
    wrong_tenant = mint_app_assertion(app=app_stub, user=None, claims=claims,
                                      groups=["g1"], user_type="member",
                                      ttl_seconds=60)  # tenant 1; verify expects 2
    # expired + long-lived: hand-mint with the SAME test keypair (the mint
    # clamps ttl, so the fixture tool writes the past/long shapes directly).
    from jose import jwt as jose_jwt
    kid = _kid(pub.decode())
    minted_at = int(time.time())
    now = minted_at
    expired = jose_jwt.encode(
        {"iss": ASSERTION_ISS, "typ": ASSERTION_TYP, "aud": "app:7", "sub": "kc-sub-test-1",
         "app_id": 7, "tenant_id": 1, "user_type": "member", "groups": ["g1"],
         "iat": now - 900, "exp": now - 600, "jti": "fix-expired"},
        priv, algorithm="RS256", headers={"kid": kid})
    long_lived = jose_jwt.encode(
        {"iss": ASSERTION_ISS, "typ": ASSERTION_TYP, "aud": "app:7", "sub": "kc-sub-test-1",
         "app_id": 7, "tenant_id": 1, "user_type": "member", "groups": ["g1"],
         "iat": now - 700, "exp": now + 100, "jti": "fix-long-lived"},
        priv, algorithm="RS256", headers={"kid": kid})
    foreign = jose_jwt.encode(
        {"iss": ASSERTION_ISS, "typ": ASSERTION_TYP, "aud": "app:7", "sub": "kc-sub-test-1",
         "app_id": 7, "tenant_id": 1, "user_type": "member", "groups": ["g1"],
         "iat": now, "exp": now + 120, "jti": "fix-foreign"},
        priv2, algorithm="RS256", headers={"kid": _kid(pub2.decode())})
    tampered = valid_app[:-3] + ("AAA" if valid_app[-3:] != "AAA" else "BBB")

    doc = jwks_document()
    fixture = {
        "minted_at": minted_at,
        "generated_by": "CORE/SDK/assertion-verify-py/tools/mint_assertion_fixture_113.py",
        "jwks": doc,
        "kid": kid,
        "assertions": {
            "valid_app": valid_app, "valid_stack": valid_stack,
            "wrong_aud": wrong_aud, "wrong_tenant": wrong_tenant,
            "expired": expired, "long_lived": long_lived,
            "foreign_key": foreign, "tampered": tampered,
        },
        "expect": {
            "valid_app": "ok", "valid_stack": "ok",
            "wrong_aud": "aud_mismatch", "wrong_tenant": "invalid",
            "expired": "expired", "long_lived": "invalid",
            "foreign_key": "invalid", "tampered": "invalid",
        },
    }
    print(MARK_A)
    print(json.dumps(fixture, indent=1))
    print(MARK_B)


main()
