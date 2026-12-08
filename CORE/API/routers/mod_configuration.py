"""DISCOVERY-DOC 113 (V:1.1.3) — MOD's own public discovery document.

Two public, unauthenticated routes serve the SAME body (the pair the JWKS
router already established):

    GET /.well-known/mod-configuration      (the spec-canonical path)
    GET /v1/.well-known/mod-configuration   (the versioned alias)

owner 12-02 asked whether MOD's address is "findable". Nothing advertised the
API base before: the apps table carries APP hostnames, the env carries BASE_DOMAIN,
and no public surface said "this is the MOD API at ...". This document is that
missing piece — a machine-readable, unauthenticated answer to "where is the API
on this host, and how do I authenticate".

Body (shape is stable; empty string = "this host refused to name itself"):

    {
      "product": "MOD",
      "version": "<PRODUCT_VERSION, the same stamp GET /version reports>",
      "api_base": "<origin, no trailing slash>",
      "llm_base": "<api_base>/v1/llm",
      "stack_call_base_template": "<api_base>/v1/stacks/{stack_id}/services/{service}/call/{path}",
      "auth": {"header": "X-API-Key", "token_url": "<api_base>/v1/api-keys/token"},
      "docs_url": "<api_base>/docs"
    }

`api_base` resolution, in order:
  1. the platform setting `platform.public_api_url` (default empty) — the
     operator's own answer, validated to a plain http(s) ORIGIN at the settings
     route (services/platform_settings.py:_validate_public_api_url);
  2. otherwise the request's own scheme + Host, honouring X-Forwarded-Proto /
     X-Forwarded-Host exactly the way routers/apps.py (app_auth_login) and the
     manager-enrolment primary-URL helper already do — a request that came
     through the Caddy/nginx edge reports the public host it hit.

LEAK FLOOR: the value is emitted only when it is a clean PUBLIC origin. A host
that is an IP (any form), localhost/0.0.0.0/[::1], a bare name with no dot, or
one under a non-public TLD (.local/.internal/.corp/.lan/.test/.invalid/.home)
yields an EMPTY api_base — a CE install reached over its LAN, from a test
client, or from inside a container never prints its internal hostname, an IP,
a tenant name or a key. Nothing else is read: no settings beyond that one
public URL, no apps table, no env secrets.

Rate-limited like the other public endpoints (utils/rate_limiter.rate_limit_ip,
per client IP) and allowlisted in tests/test_authz_endpoint_coverage.py beside
the other well-known documents (the contact file and the JWKS).
"""
from __future__ import annotations

import os
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from dependencies import get_db
from services import platform_settings as psr
from utils.rate_limiter import rate_limit_ip

router = APIRouter(tags=["well-known"])

_CACHE_CONTROL = "public, max-age=300"
_RATE_LIMIT_MAX = 30
_RATE_LIMIT_WINDOW = 60

# Hosts that are never a public address: LAN / container / test origins.
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "[::1]", "host.docker.internal"}

# TLDs reserved for internal use: a name under one of these is a private
# hostname, never the public API origin, so it is never printed.
_INTERNAL_TLDS = {".local", ".internal", ".corp", ".lan", ".test", ".invalid", ".home"}


def _safe_origin(raw: str) -> str:
    """A plain public http(s) ORIGIN, or "" when `raw` is not one.

    Mirrors services/platform_settings.py:_validate_public_api_url and is
    re-checked on EVERY render, so a drifted DB row (written before a restart,
    or by a hand-rolled INSERT) can never splice a path, query, credential or
    control character into the document."""
    if not isinstance(raw, str):
        return ""
    # Same floor as the settings validator: whitespace/control characters are
    # REFUSED, never silently trimmed (a trailing newline would otherwise splice
    # into whatever the caller renders this value next to).
    if not isinstance(raw, str) or raw != raw.strip() or not raw:
        return ""
    value = raw
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        return ""
    if not (value.startswith("http://") or value.startswith("https://")):
        return ""
    parts = urlsplit(value)
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return ""
    if parts.username or parts.password:
        return ""
    netloc = parts.netloc
    if not netloc or any(c in netloc for c in "*?#@\\%"):
        return ""
    host = netloc.split(":")[0].strip("[]").lower()
    if not host or host in _LOCAL_HOSTS:
        return ""
    # An IP in dotted form (or a bare number) is never a public address.
    if host.isdigit() or ("." in host and all(
            part.isdigit() for part in host.split(".") if part)):
        return ""
    # A bare name with no dot ("api", "internal") is not a public address.
    if "." not in host:
        return ""
    # A name under a reserved/internal-use TLD is a private hostname.
    if any(host.endswith(tld) for tld in _INTERNAL_TLDS):
        return ""
    return f"{parts.scheme}://{netloc}"


def _safe_origin_admin(raw: str) -> str:
    """A plain http(s) ORIGIN, or "" when `raw` is not one.

    Like _safe_origin but WITHOUT the private-host leak floor — the
    operator explicitly chose this value (env var or DB row), so an IP
    or localhost is allowed. Only structural checks apply (scheme, no
    path/query/fragment, no credentials, no wildcards)."""
    if not isinstance(raw, str):
        return ""
    if not raw or raw != raw.strip():
        return ""
    if any(ord(c) < 32 or ord(c) == 127 for c in raw):
        return ""
    if not (raw.startswith("http://") or raw.startswith("https://")):
        return ""
    parts = urlsplit(raw)
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return ""
    if parts.username or parts.password:
        return ""
    netloc = parts.netloc
    if not netloc or any(c in netloc for c in "*?#@\\%"):
        return ""
    return f"{parts.scheme}://{netloc}"


def _configured_base(db: Session) -> str:
    """Step 1: the operator's own public API origin, when set.

    Admin-set values (DB row or env_fallback) bypass the leak floor —
    an IP or localhost is allowed because the operator explicitly chose
    it. The leak floor applies only to the request-derived fallback."""
    try:
        return _safe_origin_admin(psr.get_setting("platform.public_api_url", db=db) or "")
    except Exception:  # noqa: BLE001 — a settings blip must never 500 the document
        return ""


def _request_origin(request: Request) -> str:
    """Step 2: the request's own scheme + Host, proxy-aware.

    X-Forwarded-Proto/X-Forwarded-Host win when present — the same reading
    routers/apps.py:app_auth_login and the manager-enrolment
    primary-URL helper already use, so the document names the public host the request actually
    hit through the edge, not the uvicorn hop behind it.

    TRUSTED-PROXY: forwarded headers are honoured ONLY when the direct TCP
    peer is a trusted proxy (loopback or docker-bridge).  An untrusted peer's
    X-Forwarded-Host is attacker-supplied and is IGNORED.  When no trusted
    proxy is detected the raw Host header is used (which is the test peer's
    own address in TestClient, never a public origin)."""
    # Honour forwarded headers only from a trusted proxy.
    _trusted = False
    try:
        from utils.client_ip import is_trusted_peer, get_trusted_networks
        peer = request.client.host if request.client else None
        _trusted = is_trusted_peer(peer, get_trusted_networks())
    except Exception:  # noqa: BLE001 — never crash the discovery doc
        pass
    if not _trusted:
        # Untrusted peer: use the raw Host header only (never forwarded).
        host = request.headers.get("host") or ""
        host = host.split(",")[0].strip()
        if not host:
            return ""
        return _safe_origin(f"{request.url.scheme or 'https'}://{host}")
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if proto not in ("http", "https"):
        proto = (request.url.scheme or "https").lower()
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    host = host.split(",")[0].strip()
    if not host:
        return ""
    return _safe_origin(f"{proto}://{host}")


def _document(request: Request, db: Session) -> dict:
    base = _configured_base(db) or _request_origin(request)
    doc = {
        "product": "MOD",
        "version": os.getenv("PRODUCT_VERSION", "1.1.4"),
        "api_base": base,
        "llm_base": f"{base}/v1/llm" if base else "",
        "stack_call_base_template": (
            f"{base}/v1/stacks/{{stack_id}}/services/{{service}}/call/{{path}}"
            if base else ""
        ),
        "auth": {
            "header": "X-API-Key",
            "token_url": f"{base}/v1/api-keys/token" if base else "",
        },
    }
    if base:
        doc["docs_url"] = f"{base}/docs"
    return doc


def _render(request: Request, db: Session) -> JSONResponse:
    response = JSONResponse(content=_document(request, db),
                            media_type="application/json")
    response.headers["Cache-Control"] = _CACHE_CONTROL
    return response


# api-lint: public-by-design: MOD discovery document — public API origin + auth spelling only, unauthenticated by design (class B)
@router.get("/.well-known/mod-configuration", response_model=dict, include_in_schema=False)
def get_mod_configuration(request: Request, db: Session = Depends(get_db)):
    """MOD discovery document at the spec-canonical, unversioned path."""
    rate_limit_ip(request, max_requests=_RATE_LIMIT_MAX, window_seconds=_RATE_LIMIT_WINDOW)
    return _render(request, db)


# api-lint: public-by-design: MOD discovery alias — same public body, unauthenticated by design (class B)
@router.get("/v1/.well-known/mod-configuration", response_model=dict, include_in_schema=False)
def get_mod_configuration_v1(request: Request, db: Session = Depends(get_db)):
    """MOD discovery document at the versioned alias (the JWKS pair's shape)."""
    rate_limit_ip(request, max_requests=_RATE_LIMIT_MAX, window_seconds=_RATE_LIMIT_WINDOW)
    return _render(request, db)
