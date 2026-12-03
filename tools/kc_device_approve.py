#!/usr/bin/env python3
"""Approve a Keycloak device code for a throwaway test user WITHOUT a browser.

Automated tests (and any scripted client) that exercise the device
authorization grant need someone to "sign in" at the verification URI.
This tool does exactly what a browser does, with the stdlib only:

  1. POST the device start (PKCE S256 pair generated here; server-held
     builds ignore the challenge fields, so the same tool works on both),
  2. GET the verification_uri_complete -> the login form,
  3. POST the throwaway user's username/password to the login form,
  4. follow the redirect chain (required-action pages included),
  5. POST the user_code to the device form (the consent/approve step),
  6. poll the token endpoint until it answers with an access token.

TEST REALMS ONLY. This tool changes no Keycloak configuration and grants
no capability anywhere: production auth, client configs, realm settings and
token lifetimes are untouched. It exists so a test harness can complete the
device flow end to end against a throwaway realm (or the harness Keycloak
with a throwaway user), which a browser cannot do in CI.

Password comes from a file (never argv, never printed). Output is a small
JSON summary; the access token itself is never printed (only its claim
names and length).

Usage:
  kc_device_approve.py --kc-base http://127.0.0.1:8080 --realm testrealm \
      --client doc113-cli --user tester-1 --password-file ./pw.txt
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import secrets as _secrets
import sys
import time
import urllib.parse
from html import unescape

import http.client


COOKIES: dict[str, str] = {}


def _req(host, port, method, path, form=None, referer=None):
    """One plain HTTP call; keeps a tiny cookie jar. Returns (status, text, location)."""
    headers = {}
    if COOKIES:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in COOKIES.items())
    if form is None:
        headers["Accept"] = "text/html"
    if referer:
        headers["Referer"] = referer
    body = None
    if form is not None:
        body = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers["Content-Length"] = str(len(body))
    conn = http.client.HTTPConnection(host, port, timeout=15)
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    data = resp.read().decode("utf-8", "replace")
    for sc in resp.headers.get_all("Set-Cookie") or []:
        kv = sc.split(";")[0]
        k, _, v = kv.partition("=")
        COOKIES[k] = v
    loc = resp.headers.get("Location") or ""
    return resp.status, data, loc


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--kc-base", required=True, help="Keycloak base URL (scheme://host:port)")
    ap.add_argument("--realm", required=True)
    ap.add_argument("--client", required=True, help="public client id with the device grant ON")
    ap.add_argument("--user", required=True, help="throwaway test user username")
    ap.add_argument("--password-file", required=True, help="file holding the test user password (never printed)")
    ap.add_argument("--timeout", type=int, default=120, help="poll budget seconds (default 120)")
    a = ap.parse_args()

    scheme, rest = a.kc_base.split("://", 1)
    if scheme != "http":
        print("error: this harness tool speaks plain http to a test realm", file=sys.stderr)
        return 2
    host, _, port_s = rest.partition(":")
    port = int(port_s) if port_s else 80
    cookies: dict[str, str] = {}
    realm, client, user = a.realm, a.client, a.user

    with open(a.password_file, encoding="utf-8") as fh:
        password = fh.read().strip()

    verifier = base64.urlsafe_b64encode(_secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()

    st, body, _ = _req(host, port, "POST", f"/realms/{realm}/protocol/openid-connect/auth/device",
                       {"client_id": client, "code_challenge": challenge,
                        "code_challenge_method": "S256"})
    if st != 200:
        print(f"device start failed: http {st}", file=sys.stderr)
        return 1
    d = json.loads(body)
    device_code, user_code = d["device_code"], d["user_code"]
    interval = int(d.get("interval", 5))

    st, page, loc = _req(host, port, "GET", f"/realms/{realm}/device?user_code={user_code}")
    if loc:
        st, page, _ = _req(host, port, "GET", loc, referer=f"/realms/{realm}/device")
    m = re.search(r'<form[^>]*action="([^"]+)"', page)
    if not m:
        print("login form not found on the verification page", file=sys.stderr)
        return 1
    login_action = unescape(m.group(1))

    st, page, loc = _req(host, port, "POST", login_action,
                         {"username": user, "password": password, "remember": "on"},
                         referer=f"/realms/{realm}/device")
    while loc:
        st, page, loc = _req(host, port, "GET", loc, referer=f"/realms/{realm}/device")

    m2 = re.search(r'<form[^>]*action="([^"]+)"', page)
    if not m2:
        print("device user_code form not found after login", file=sys.stderr)
        return 1
    code_action = unescape(m2.group(1))
    st, body, loc = _req(host, port, "POST", code_action, {"user_code": user_code},
                         referer=f"/realms/{realm}/device")
    approved = False
    if loc:
        st, page2, _ = _req(host, port, "GET", loc, referer=f"/realms/{realm}/device")
        approved = "Device Login Successful" in page2

    deadline = time.time() + a.timeout
    while time.time() < deadline:
        st, body, _ = _req(host, port, "POST", f"/realms/{realm}/protocol/openid-connect/token",
                           {"grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                            "device_code": device_code, "client_id": client,
                            "code_verifier": verifier})
        j = json.loads(body)
        if st == 200 and "access_token" in j:
            claims = json.loads(base64.urlsafe_b64decode(j["access_token"].split(".")[1] + "=="))
            print(json.dumps({
                "result": "token",
                "approval_page_saw": "Device Login Successful" if approved else None,
                "http": st,
                "claim_names": sorted(claims.keys()),
                "azp": claims.get("azp"),
                "has_refresh_token": "refresh_token" in j,
            }))
            return 0
        if j.get("error") in ("authorization_pending", "slow_down"):
            time.sleep(interval)
            continue
        print(json.dumps({"result": "error", "http": st, "error": j.get("error")}))
        return 1
    print(json.dumps({"result": "timeout"}))
    return 1


if __name__ == "__main__":
    sys.exit(main())
