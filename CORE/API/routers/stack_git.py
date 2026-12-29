"""GIT-BROKER-TOKEN-1128 — the brokered git credentials token route (option
B2, owner Tim 11-28).

    POST /v1/stacks/{stack_id}/git/token

A stack's worker (holding ONLY its stack identity token file) asks MOD for a
git credential. MOD decides against the per-stack git policy (services/
stack_git_policy.py, default deny) and answers with a 120 s
``mod-stack-git-v1`` token plus the proxy URL; the REAL upstream credential
(tenant vault secret ``git_broker_<alias>``) never goes near the worker —
the smart-HTTP proxy routes (briefs 3-4, added to THIS router) attach it
server-side.

Auth is a DEDICATED dependency (never ``require_bearer_or_api_key``, never
the shared funnel, no stack_identity allowlist entry — same rule as
routers/stack_obo.py): the identity token is verified with
``verify_stack_identity_token``, the stack row is resolved in the token's
tenant (a foreign tenant's stack 404s, no existence oracle; a torn_down
stack is not found), and the token's ``stack_id`` claim must equal the path
id (a valid identity token of ANOTHER stack -> 403 identity_wrong_stack).
Every outcome (allow AND deny, including 401 with ``user_id=null``) writes
ONE ``stack_git_token`` audit row in a ``finally``; a failed audit write
REFUSES with 503 ``git_audit_unavailable`` and NO token is returned (fail
closed). Rate limit: 429 ``git_rate_limited`` from the per-stack bucket.
The minted token's jti is NOT written to the use table at mint time — the
first proxied call creates the row (brief 3).
"""
from __future__ import annotations

import re
from typing import Optional

import asyncio
import httpx
import logging
from fastapi import APIRouter, Depends, HTTPException, Request, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

import models
from dependencies import get_db
from services import platform_settings as _platform_settings
from services import stack_git_policy as _git_policy
from services import stack_git_broker as _git_broker
from services import stack_git_source as _git_source
from services import stack_git_merge as _git_merge
from utils.build_task_token import (verify_stack_identity_token,
                                    verify_stack_git_token,
                                    mint_stack_git_token,
                                    GIT_TOKEN_TYPE,
                                    STACK_GIT_TOKEN_MAX_TTL_SECONDS)

router = APIRouter(prefix="/stacks", tags=["Stack Git Broker"])

logger = logging.getLogger(__name__)

GENERIC_401 = "Invalid credentials"


class GitTokenIn(BaseModel):
    """POST body (C6): ``repo`` is the policy alias, ``op`` fetch|push.
    ``extra="forbid"``: an unknown key 422s."""
    model_config = ConfigDict(extra="forbid")
    repo: str
    op: str


class GitTokenOut(BaseModel):
    """Response (C6): the 120 s git token, its TTL, and the proxy URL the
    worker hands to git (built from THIS request's base url + the path —
    never from request input beyond the validated path id/alias)."""
    token: str
    expires_in: int
    url: str


def _path_stack_id(request: Request) -> int:
    """The {stack_id} path param of this route (the dependency runs before
    the handler sees its kwargs)."""
    m = re.search(r"/stacks/(\d+)/git/", request.url.path or "")
    # GIT-BROKER-MERGE-1128: the same dependency guards the merge route, so
    # the path id is taken from /stacks/<id>/git/ (the token route's own
    # /git/token is a subset of it).
    return int(m.group(1)) if m else -1


def _require_stack_git_identity(
        request: Request,
        authorization: Optional[str] = Header(None),
        db: Session = Depends(get_db),
):
    """The dedicated credential check (never any shared auth funnel — same
    pattern as stack_obo._require_stack_obo_credentials): returns a ctx dict
    with a ``denial`` string instead of raising, so the route's ``finally``
    audits EVERY outcome (401 included, with user_id null)."""
    ctx = {"denial": None, "stack": None, "ident": None, "source": None}
    # GIT-BROKER-SOURCE-NET-1128 (owner Tim 11-28 Q5 A): the source class is
    # decided BEFORE ANY token or credential work, so a stolen identity
    # token replayed from outside the stack network is refused without
    # ever being verified, minted against, or spent.
    allowed, source = _git_source.source_decision(request, db)
    ctx["source"] = source
    if not allowed:
        ctx["denial"] = "source_not_allowed"
        return ctx
    token_a = (authorization or "")[7:].strip() \
        if (authorization or "").lower().startswith("bearer ") else ""
    ident = verify_stack_identity_token(token_a, db=db) if token_a else None
    if ident is None:
        ctx["denial"] = "identity_token_invalid"
        return ctx
    ctx["ident"] = ident
    # The stack row is resolved in the CALLER's tenant (from the verified
    # identity token): a foreign tenant's stack id is invisible -> 404
    # (stack_obo pattern; no crud helper fits here).
    # r5-lock-ok: dedicated git broker credential dependency
    stack = (db.query(models.PersistentStack)
             .filter(models.PersistentStack.id == _path_stack_id(request),
                     models.PersistentStack.tenant_id == ident.get("tenant_id"))
             .first())
    if stack is None or getattr(stack, "status", None) == "torn_down":
        ctx["denial"] = "stack_not_found"
        return ctx
    ctx["stack"] = stack
    if int(ident.get("stack_id", -1)) != int(stack.id):
        ctx["denial"] = "identity_wrong_stack"
        return ctx
    return ctx


def _deny(status: int, code: str,
          reason: Optional[str] = None):
    """C7 body: {"detail": "<code>"}; ``reason`` ONLY for git_policy_denied.
    A JSONResponse (not HTTPException) so the body is FLAT; the route
    returns it from inside its try, so the ``finally`` audit still runs."""
    body = {"detail": code}
    if reason is not None:
        body["reason"] = reason
    return JSONResponse(status_code=status, content=body)


@router.post("/{stack_id}/git/token", summary="Mint a 120 s git broker token",
             response_model=GitTokenOut)
async def stack_git_token(
        stack_id: int,
        request: Request,
        body: GitTokenIn,
        db: Session = Depends(get_db),
        creds: dict = Depends(_require_stack_git_identity),
):
    """Mint the git token after the policy decision (C6/C7).

    Order: identity ctx (401 generic / 404 stack_not_found / 403
    identity_wrong_stack) -> rate bucket (429 git_rate_limited) ->
    ``decide_token`` (403 git_disabled / 503 git_broker_not_configured /
    403 git_policy_denied + reason) -> mint (TTL clamped 120 s). ONE
    ``stack_git_token`` audit row per outcome in a ``finally``; audit
    failure -> 503 git_audit_unavailable and NO token (fail closed).
    """
    stack = creds["stack"]
    ident = creds["ident"]
    alias = body.repo
    op = body.op
    tenant_id = (stack.tenant_id if stack is not None
                 else (ident.get("tenant_id") if ident else None))

    outcome = "error:500"
    deny_reason: Optional[str] = None
    upstream: Optional[str] = None
    source = creds.get("source") or {}
    # 12-21.REPO-ACCESS-GRANTS (§4.1): the grant-ladder audit context
    # (repo_id/grant_ids/scope on a denial, the legacy_ok unlinked flag on
    # an allow) — None unless the ladder spoke.
    grant_details: Optional[dict] = None
    try:
        if creds["denial"] == "source_not_allowed":
            # GIT-BROKER-SOURCE-NET-1128: enforce mode refused a non-stack
            # source. ONE audit row (result denied, deny_reason
            # source_not_allowed, remote_ip_class from the classifier);
            # fail closed like every other audit.
            outcome = "denied:source_not_allowed"
            deny_reason = "source_not_allowed"
            return _deny(403, "source_not_allowed")
        if creds["denial"] == "identity_token_invalid":
            outcome = "denied:identity_token_invalid"
            return _deny(401, GENERIC_401)
        elif creds["denial"] == "stack_not_found":
            outcome = "denied:stack_not_found"
            return _deny(404, "stack_not_found")
        elif creds["denial"] == "identity_wrong_stack":
            outcome = "denied:identity_wrong_stack"
            return _deny(403, "identity_wrong_stack")
        if op not in ("fetch", "push"):
            outcome = "denied:op_not_allowed"
            deny_reason = "op_not_allowed"
            return _deny(403, "git_policy_denied", "op_not_allowed")
        if not _git_broker._git_rate_ok(db, stack_id):
            outcome = "denied:git_rate_limited"
            return _deny(429, "git_rate_limited")
        ok, status, code, reason = _git_broker.decide_token(db, stack, alias, op)
        if not ok:
            outcome = f"denied:{code}"
            deny_reason = reason
            return _deny(status, code, reason)
        # 12-21.REPO-ACCESS-GRANTS (§4.1): the grant ladder runs AFTER the
        # policy decision — linked entries need the effective read/write,
        # unlinked aliases follow the mode ladder (off: invisible; legacy_ok:
        # proceed + audit flag; enforce: grant_denied/not_linked). ONE brain:
        # services/stack_git_broker.grant_check.
        repo_entry = _git_policy.repo_policy(stack, alias)
        deny_code, deny_reason2, gextra, _geff = _git_broker.grant_check(
            db, stack, repo_entry, want_write=(op == "push"))
        if deny_code is not None:
            outcome = f"denied:{deny_code}"
            deny_reason = deny_reason2
            grant_details = gextra
            return _deny(403, deny_code, deny_reason2)
        if gextra:
            grant_details = gextra  # legacy_ok unlinked flag (allow row)
        try:
            token = mint_stack_git_token(
                stack_id=int(stack.id), tenant_id=int(stack.tenant_id),
                alias=alias, op=op)
        except ValueError:
            outcome = "denied:invalid_body"
            return _deny(422, "invalid body")
        # FIX-GIT-BROKER-REVIEW-A2-1128 (M-7): the minted url's origin comes
        # from stacks.git.public_base_url, else (behind a TRUSTED edge only)
        # the forwarded public host, else the validated local base — NEVER
        # the raw Host header of an untrusted peer.
        base = _git_source.public_base_url(request, db)
        payload = {
            "token": token,
            "expires_in": STACK_GIT_TOKEN_MAX_TTL_SECONDS,
            "url": (f"{base}/v1/stacks/{stack_id}/git/{alias}.git"
                    if base else
                    f"/v1/stacks/{stack_id}/git/{alias}.git"),
        }
        outcome = "allowed"
        repo = _git_policy.repo_policy(stack, alias)
        upstream = repo.upstream if repo is not None else None
        return JSONResponse(status_code=200, content=payload)
    finally:
        audited = _git_broker._audit_git(
            db, event_name="stack_git_token", tenant_id=tenant_id,
            stack_id=(stack.id if stack is not None else stack_id),
            alias=alias, upstream=upstream, op=op, result=outcome,
            deny_reason=deny_reason, user_id=None,
            remote_ip_class=source.get("cls"),
            ip_prefix=_git_source.ip_prefix(source.get("ip")),
            details_extra=grant_details)
        if not audited:
            # FAIL CLOSED: a refused audit write refuses the whole mint —
            # no token is returned (same rule as stack_obo._audit).
            raise HTTPException(status_code=503,
                                detail="git_audit_unavailable")



# ---------------------------------------------------------------------------
# GIT-BROKER-PROXY-READ-1128 — the streaming read side of the git smart-HTTP
# proxy: GET .../git/{alias}.git/info/refs and POST .../git/{alias}.git/git-upload-pack.
# The worker presents HTTP Basic (username exactly ``mod``, password = the
# 120 s mod-stack-git-v1 token); the REAL upstream credential (tenant vault
# secret git_broker_<alias>) is attached SERVER-side per request and never
# goes near the worker.
# ---------------------------------------------------------------------------

from starlette.responses import Response, StreamingResponse
from starlette.background import BackgroundTask

GIT_REALM = 'Basic realm="mod-git"'
GIT_MAX_UPLOAD_PACK_REQUEST_BYTES = 8 * 1024 * 1024  # request-body cap (C7 413 request_too_large)
_GIT_ALIAS_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def _git_basic(authorization):
    """Parse the Basic header -> (username, password) or None. The password
    (the git token) is never logged and never echoed."""
    if not authorization or not authorization.lower().startswith("basic "):
        return None
    import base64
    try:
        raw = base64.b64decode(authorization[6:].strip()).decode(
            "utf-8", "ignore")
    except Exception:  # noqa: BLE001 — a malformed header is simply no creds
        return None
    if ":" not in raw:
        return None
    user, _, pwd = raw.partition(":")
    return (user, pwd)


def _require_stack_git_basic(
        request: Request, stack_id: int, alias: str,
        authorization: Optional[str] = Header(None),
        db: Session = Depends(get_db),
):
    """Dedicated Basic credential check for the proxy routes (never the
    shared funnel — same shape as _require_stack_git_identity). Returns a
    ctx dict with a ``denial`` string so the route can audit every outcome.
    A MISSING header is a plain 401 with NO audit row (git probes
    anonymously before it ever calls the helper); every other 401 IS
    audited with user_id null and carries WWW-Authenticate: Basic."""
    ctx = {"denial": None, "claims": None, "stack": None, "policy": None,
           "source": None}
    # GIT-BROKER-SOURCE-NET-1128: source decision BEFORE the Basic header is
    # parsed and before verify_stack_git_token ever runs — a token stolen
    # from a stack and replayed from the internet is refused without being
    # verified or spent (no stack_git_token_uses row, no vault read).
    allowed, source = _git_source.source_decision(request, db)
    ctx["source"] = source
    if not allowed:
        ctx["denial"] = "source_not_allowed"
        return ctx
    if not _GIT_ALIAS_RE.match(alias or ""):
        # traversal / encoded-dot / extra-segment aliases never route here;
        # if one does it is not a policy alias -> 404, no existence oracle.
        ctx["denial"] = "alias_invalid"
        return ctx
    pair = _git_basic(authorization)
    if pair is None:
        ctx["denial"] = "no_credentials"  # 401, NOT audited
        return ctx
    user, pwd = pair
    if user != "mod":
        ctx["denial"] = "bad_credentials"
        return ctx
    claims = verify_stack_git_token(pwd, expected_stack_id=int(stack_id),
                                    expected_alias=alias, db=db)
    if claims is None:
        ctx["denial"] = "bad_credentials"
        return ctx
    ctx["claims"] = claims
    stack, policy = _git_broker.resolve_stack_for_git(
        db, int(stack_id), int(claims.get("tenant_id") or -1))
    if stack is None:
        ctx["denial"] = "stack_not_found"
        return ctx
    ctx["stack"] = stack
    ctx["policy"] = policy
    if int(claims.get("stack_id", -1)) != int(stack_id):
        ctx["denial"] = "identity_wrong_stack"
        return ctx
    return ctx


def _git_deny(status: int, code: str, reason: Optional[str] = None,
              www: bool = False):
    """C7 body {"detail": "<code>"} (+ reason only for git_policy_denied).
    Every 401 on a proxy route carries WWW-Authenticate: Basic realm="mod-git"
    or git never calls the credential helper."""
    body = {"detail": code}
    if reason is not None:
        body["reason"] = reason
    headers = {"WWW-Authenticate": GIT_REALM} if www else None
    return JSONResponse(status_code=status, content=body, headers=headers)


def _git_stream(db, resp_up, client, *, audit_row, stack_id, tenant_id,
                alias, upstream, op, jti, bytes_in, refs=None,
                counted=None, source=None, quarantine_extra=None):
    """StreamingResponse over the upstream, with a response-header WHITELIST
    (Content-Type, Cache-Control, Expires, Pragma — never Set-Cookie,
    WWW-Authenticate or Server), a running byte count against
    ``stacks.git.max_response_bytes`` (over-cap aborts the stream and the
    audit row says response_cap), and a background task that closes the
    upstream response + client, releases the concurrency slot (even on a
    client disconnect) and best-effort updates the SAME audit row's result
    to ok | response_cap | upstream_error | aborted."""
    # M-4 (review FIX-GIT-BROKER-REVIEW-A1-1128): conservative read — on a
    # settings failure min(default, last known), never higher than default.
    cap = _git_broker._git_conservative("stacks.git.max_response_bytes",
                                        2147483648, db)
    out_headers = {}
    for key in _git_broker._GIT_FORWARD_RESPONSE_HEADERS:
        val = resp_up.headers.get(key)
        if val is not None:
            out_headers[key] = val
    state = {"result": "ok", "bytes_out": 0, "finished": False}

    async def _chunks():
        total = 0
        try:
            async for chunk in resp_up.aiter_raw():
                total += len(chunk)
                if total > cap:
                    state["result"] = "response_cap"
                    # M-6: record the FINAL byte total on the over-cap
                    # return — the audit row used to under-report bytes_out.
                    state["bytes_out"] = total
                    return
                yield chunk
            state["finished"] = True
        except BaseException:  # noqa: BLE001 — disconnect / upstream error mid-stream
            state["result"] = "upstream_error"

    async def _cleanup():
        try:
            await resp_up.aclose()
        except Exception:  # noqa: BLE001
            pass
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001
            pass
        _git_broker.release_slot(stack_id)
        if counted is not None and counted.get("over"):
            # brief 4: the REQUEST-side cap tripped while streaming (the
            # upstream request was cut short): the client sees a broken
            # stream and the audit row says push_cap.
            result = "push_cap"
        elif state["finished"]:
            result = "ok"
        elif state["result"] in ("response_cap", "upstream_error"):
            result = state["result"]
        else:
            result = "aborted"
        src = source or {}
        _git_broker._audit_git_close(
            db, row_id=audit_row, stack_id=stack_id, tenant_id=tenant_id,
            alias=alias, upstream=upstream, op=op, jti=jti, result=result,
            bytes_in=(counted.get("n") if counted is not None
                      else bytes_in),
            bytes_out=state["bytes_out"], refs=refs,
            remote_ip_class=src.get("cls"),
            ip_prefix=_git_source.ip_prefix(src.get("ip")),
            extra=quarantine_extra)

    return StreamingResponse(_chunks(), headers=out_headers,
                             background=BackgroundTask(_cleanup))


GIT_ADVERTISEMENT_TYPES = {
    "git-upload-pack": "application/x-git-upload-pack-advertisement",
    "git-receive-pack": "application/x-git-receive-pack-advertisement",
}


def _git_advertisement_preamble(body: bytes, service: str) -> bytes:
    """F-1 (FIX-GIT-BROKER-PUSH-1129): the info/refs body MUST carry the
    ``# service=<service>`` preamble the CLIENT asked for. An upstream that
    ignores the ``?service=`` query (the hub answered a push request with the
    upload-pack advertisement) is normalized HERE: the leading ``# service=``
    pkt-line is rewritten with the right service (its own 4-hex length
    recomputed); everything after the preamble is forwarded UNCHANGED. A body
    that already carries the right preamble, or one that starts with anything
    else (a flush / a ref line), is returned untouched."""
    want = f"# service={service}".encode()
    if len(body) < 5:
        return body
    try:
        n = int(body[:4], 16)
    except ValueError:
        return body
    if n < 4 or n > len(body):
        return body
    line = body[4:n]
    if not line.startswith(b"# service="):
        return body
    if line.rstrip(b"\n") == want:
        return body
    return (f"{len(want) + 5:04x}".encode("ascii") + want + b"\n"
            + body[n:])


async def _git_advertisement(db, resp_up, client, *, audit_row, stack_id,
                             tenant_id, alias, upstream, op, jti, service,
                             source=None):
    """Buffered relay of ONE info/refs advertisement (F-1). The advertisement
    is small and must be REWRITTEN as a whole (the preamble pkt-line), so the
    push advertisement is not streamed chunk-wise; the fetch (upload-pack,
    protocol v2 included) keeps the streaming path unchanged. Same audit
    close + slot release + header whitelist as _git_stream; the Content-Type
    is the upstream's when it already matches the service, else the
    advertisement type for the service the client asked."""
    cap = _git_broker._git_conservative("stacks.git.max_response_bytes",
                                        2147483648, db)
    out_headers = {}
    for key in _git_broker._GIT_FORWARD_RESPONSE_HEADERS:
        val = resp_up.headers.get(key)
        if val is not None:
            out_headers[key] = val
    want_type = GIT_ADVERTISEMENT_TYPES[service]
    got_type = resp_up.headers.get("Content-Type") or ""
    if want_type not in got_type:
        out_headers["Content-Type"] = want_type
    buf = bytearray()
    result = "ok"
    try:
        async for chunk in resp_up.aiter_raw():
            if len(buf) + len(chunk) > cap:
                result = "response_cap"
                break
            buf += chunk
    except BaseException:  # noqa: BLE001 — disconnect / upstream error
        result = "upstream_error"
    finally:
        try:
            await resp_up.aclose()
        except Exception:  # noqa: BLE001
            pass
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001
            pass
        _git_broker.release_slot(stack_id)
    body = bytes(_git_advertisement_preamble(bytes(buf), service))
    src = source or {}
    _git_broker._audit_git_close(
        db, row_id=audit_row, stack_id=stack_id, tenant_id=tenant_id,
        alias=alias, upstream=upstream, op=op, jti=jti, result=result,
        bytes_in=0, bytes_out=len(body), refs=None,
        remote_ip_class=src.get("cls"),
        ip_prefix=_git_source.ip_prefix(src.get("ip")))
    return Response(content=body, headers=out_headers)


def _git_deny_audited(db, *, stack_id, tenant_id, alias, upstream, op, jti,
                      status, code, reason, www=False, source=None,
                      details_extra=None):
    """ONE stack_git_op row with result denied + deny_reason for a denial
    (C6: denials are audited too, and the audit is FAIL CLOSED — a failed
    write refuses 503 git_audit_unavailable and nothing is forwarded).
    ``source`` (the classifier's dict) supplies remote_ip_class + ip_prefix
    on EVERY row (GIT-BROKER-SOURCE-NET-1128). ``details_extra`` (12-21
    REPO-ACCESS-GRANTS §4.5) carries the grant-ladder context — repo_id /
    grant_ids / scope — on grant denials; ids only, never path contents
    beyond the matched pattern or any credential."""
    src = source or {}
    ok = _git_broker._audit_git(
        db, event_name="stack_git_op", tenant_id=tenant_id,
        stack_id=stack_id, alias=alias, upstream=upstream, op=op,
        result="denied", deny_reason=reason or code, jti=jti,
        remote_ip_class=src.get("cls"),
        ip_prefix=_git_source.ip_prefix(src.get("ip")),
        details_extra=details_extra)
    if not ok:
        raise HTTPException(status_code=503, detail="git_audit_unavailable")
    return _git_deny(status, code, reason, www=www)


@router.get("/{stack_id}/git/{alias}.git/info/refs",
            summary="git smart-HTTP info/refs (brokered read)",
            response_model=None, response_class=Response)
async def stack_git_info_refs(
        stack_id: int, alias: str, request: Request,
        service: Optional[str] = None,
        db: Session = Depends(get_db),
        creds: dict = Depends(_require_stack_git_basic),
):
    """Advertise refs for the brokered read (upload-pack only in this brief).

    Order (C7): Basic creds -> service gate (git-upload-pack;
    git-receive-pack -> 403 git_policy_denied reason op_not_allowed until
    brief 4; any other or missing service -> 404) -> ``stacks.git.enabled``
    -> policy read flag -> token use-gate (phase ``info_refs``) ->
    concurrency slot -> vault credential -> ONE ``stack_git_op`` row with
    result ``allowed`` written BEFORE forwarding (fail closed) -> stream.

    GIT-BROKER-SOURCE-NET-1128: the source decision runs FIRST inside the
    dependency (before the Basic header is parsed); a refusal is 403
    source_not_allowed with ONE audit row.
    """
    if creds["denial"] == "source_not_allowed":
        return _git_deny_audited(db, source=creds.get("source"),
                                 stack_id=stack_id, tenant_id=None,
                                 alias=alias, upstream=None, op=None, jti=None,
                                 status=403, code="source_not_allowed",
                                 reason=None)
    if creds["denial"] == "no_credentials":
        # git's anonymous probe: 401 + WWW-Authenticate, NO audit row.
        return _git_deny(401, GENERIC_401, www=True)
    claims = creds["claims"] or {}
    stack = creds["stack"]
    tenant_id = (int(stack.tenant_id) if stack is not None else None)
    op = claims.get("op")
    jti = claims.get("jti")
    if creds["denial"] == "bad_credentials":
        return _git_deny_audited(db, source=creds.get("source"), stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=None, op=op, jti=jti,
                                 status=401, code=GENERIC_401,
                                 reason="bad_credentials", www=True)
    if creds["denial"] in ("alias_invalid", "stack_not_found"):
        return _git_deny_audited(db, source=creds.get("source"), stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=None, op=op, jti=jti,
                                 status=404, code="stack_not_found",
                                 reason=creds["denial"])
    if creds["denial"] == "identity_wrong_stack":
        return _git_deny_audited(db, source=creds.get("source"), stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=None, op=op, jti=jti,
                                 status=403, code="identity_wrong_stack",
                                 reason="identity_wrong_stack")
    # GIT-BROKER-PUSH-POLICY-1128: service=git-receive-pack is now allowed
    # here for a PUSH token on a write-enabled alias (brief 4, C5: a fetch
    # token on receive-pack -> op_not_allowed; policy write false ->
    # write_not_allowed; a push token is ALSO accepted on upload-pack — the
    # gate below only requires the alias be readable for info/refs).
    if service not in ("git-upload-pack", "git-receive-pack"):
        return _git_deny(404, "stack_not_found")
    if not _git_broker._git_conservative("stacks.git.enabled", False, db):
        # M-4: a settings-read failure is treated as DISABLED (fail closed)
        return _git_deny_audited(db, source=creds.get("source"), stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=None, op=op, jti=jti,
                                 status=403, code="git_disabled",
                                 reason="git_disabled")
    repo = _git_policy.repo_policy(stack, alias)
    if repo is None:
        return _git_deny_audited(
            db, source=creds.get("source"), stack_id=stack_id, tenant_id=tenant_id, alias=alias,
            upstream=None, op=op, jti=jti, status=403,
            code="git_policy_denied",
            reason=("alias_unknown" if _git_policy.policy_for_stack(stack).enabled
                    else "policy_disabled"))
    if not repo.read:
        return _git_deny_audited(db, source=creds.get("source"), stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=repo.upstream, op=op,
                                 jti=jti, status=403,
                                 code="git_policy_denied", reason="read_not_allowed")
    # brief 4: the advertisement for a push (service=git-receive-pack) needs
    # the alias to be WRITE-enabled AND a push token (C5: a fetch token is
    # accepted on upload-pack only).
    if service == "git-receive-pack":
        if not repo.write:
            return _git_deny_audited(db, stack_id=stack_id, tenant_id=tenant_id,
                                     alias=alias, upstream=repo.upstream, op=op,
                                     jti=jti, status=403,
                                     code="git_policy_denied",
                                     reason="write_not_allowed")
        if op != "push":
            return _git_deny_audited(db, stack_id=stack_id, tenant_id=tenant_id,
                                     alias=alias, upstream=repo.upstream, op=op,
                                     jti=jti, status=403,
                                     code="git_policy_denied",
                                     reason="op_not_allowed")
    # 12-21.REPO-ACCESS-GRANTS (§4.2): the grant ladder on the read side —
    # a linked entry needs the effective read/write for the token's op;
    # unlinked aliases follow the mode ladder (off invisible / legacy_ok
    # proceeds / enforce grant_denied not_linked). ONE brain: grant_check.
    deny_code, deny_reason, gextra, _geff = _git_broker.grant_check(
        db, stack, repo, want_write=(op == "push"))
    if deny_code is not None:
        return _git_deny_audited(db, source=creds.get("source"),
                                 stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=repo.upstream, op=op,
                                 jti=jti, status=403, code=deny_code,
                                 reason=deny_reason, details_extra=gextra)
    if not _git_broker.consume_git_token_use(db, claims, "info_refs"):
        return _git_deny(401, GENERIC_401, www=True)  # replayed/expired: generic body
    if not _git_broker._git_rate_ok(db, stack_id):
        return _git_deny(429, "git_rate_limited")
    if not _git_broker.acquire_slot(db, stack_id):
        return _git_deny(429, "git_concurrency_limited")
    secret = _git_broker.get_bot_credential(db, tenant_id, alias, stack=stack)
    url = _git_broker.upstream_url(db, repo.upstream, "/info/refs")
    if url is None or secret is None:
        _git_broker.release_slot(stack_id)
        return _git_deny(503, "git_broker_not_configured")
    audit_row = _git_broker._audit_git_open(
        db, stack_id=stack_id, tenant_id=tenant_id, alias=alias,
        upstream=repo.upstream, op=op, jti=jti,
        remote_ip_class=(creds.get("source") or {}).get("cls"),
        ip_prefix=_git_source.ip_prefix((creds.get("source") or {}).get("ip")))
    if audit_row is None:
        # FAIL CLOSED: nothing forwarded.
        _git_broker.release_slot(stack_id)
        raise HTTPException(status_code=503, detail="git_audit_unavailable")
    # F-1 (FIX-GIT-BROKER-PUSH-1129): the advertisement MUST be requested
    # upstream with the SAME service the client asked for. Relaying
    # service=git-upload-pack for a push makes git die
    # "info/refs not valid: is this a git repository?" - no real git client
    # can ever start a push through the broker.
    got = await _git_broker.open_git_upstream(
        db, method="GET", url=f"{url}?service={service}",
        body=b"", request_headers=dict(request.headers), secret=secret)
    if got is None:
        _git_broker.release_slot(stack_id)
        return _git_deny_audited(db, source=creds.get("source"), stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=repo.upstream, op=op,
                                 jti=jti, status=502,
                                 code="upstream_git_unavailable",
                                 reason="upstream_error")
    resp_up, client = got
    if service == "git-receive-pack":
        # F-1: the PUSH advertisement is relayed buffered so its preamble
        # ("# service=git-receive-pack") and its Content-Type can be
        # normalized for the service the client asked (v2 handling stays a
        # FETCH-only feature: a receive-pack advertisement is v0/v1).
        return await _git_advertisement(
            db, resp_up, client, audit_row=audit_row, stack_id=stack_id,
            tenant_id=tenant_id, alias=alias, upstream=repo.upstream, op=op,
            jti=jti, service=service, source=creds.get("source"))
    return _git_stream(db, resp_up, client, audit_row=audit_row,
                       stack_id=stack_id, tenant_id=tenant_id, alias=alias,
                       upstream=repo.upstream, op=op, jti=jti, bytes_in=0,
                       source=creds.get("source"))


@router.post("/{stack_id}/git/{alias}.git/git-upload-pack",
             summary="git smart-HTTP git-upload-pack (brokered read)",
             response_model=None, response_class=Response)
async def stack_git_upload_pack(
        stack_id: int, alias: str, request: Request,
        db: Session = Depends(get_db),
        creds: dict = Depends(_require_stack_git_basic),
):
    """Relay one git-upload-pack request (the ls-refs / fetch POSTs of a
    protocol-v2 clone).

    Same order as info/refs with the token use-gate phase ``rpc``; the
    request body is read fully under a hard cap of
    ``GIT_MAX_UPLOAD_PACK_REQUEST_BYTES`` (8 MiB) -> 413 ``request_too_large``
    (``push_too_large`` belongs to brief 4's receive-pack). The body bytes
    are forwarded UNCHANGED (git gzips large upload-pack bodies with
    Content-Encoding: gzip — we never decode).

    GIT-BROKER-SOURCE-NET-1128: same source decision first (inside the
    dependency); a refusal is 403 source_not_allowed with ONE audit row.
    """
    if creds["denial"] == "source_not_allowed":
        return _git_deny_audited(db, source=creds.get("source"),
                                 stack_id=stack_id, tenant_id=None,
                                 alias=alias, upstream=None, op=None, jti=None,
                                 status=403, code="source_not_allowed",
                                 reason=None)
    if creds["denial"] == "no_credentials":
        return _git_deny(401, GENERIC_401, www=True)
    claims = creds["claims"] or {}
    stack = creds["stack"]
    tenant_id = (int(stack.tenant_id) if stack is not None else None)
    op = claims.get("op")
    jti = claims.get("jti")
    if creds["denial"] == "bad_credentials":
        return _git_deny_audited(db, source=creds.get("source"), stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=None, op=op, jti=jti,
                                 status=401, code=GENERIC_401,
                                 reason="bad_credentials", www=True)
    if creds["denial"] in ("alias_invalid", "stack_not_found"):
        return _git_deny_audited(db, source=creds.get("source"), stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=None, op=op, jti=jti,
                                 status=404, code="stack_not_found",
                                 reason=creds["denial"])
    if creds["denial"] == "identity_wrong_stack":
        return _git_deny_audited(db, source=creds.get("source"), stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=None, op=op, jti=jti,
                                 status=403, code="identity_wrong_stack",
                                 reason="identity_wrong_stack")
    # M-1 (review FIX-GIT-BROKER-REVIEW-A1-1128): check the DECLARED
    # Content-Length against the 8 MiB cap BEFORE reading anything, then read
    # BOUNDED (stream, bail at cap+1) so an over-cap body is never fully
    # buffered in memory.
    cl_header = request.headers.get("content-length")
    declared = int(cl_header) if (cl_header or "").isdigit() else None
    if declared is not None and declared > GIT_MAX_UPLOAD_PACK_REQUEST_BYTES:
        return _git_deny(413, "request_too_large")
    body = b""
    try:
        async for chunk in request.stream():
            if not chunk:
                break
            body += chunk
            if len(body) > GIT_MAX_UPLOAD_PACK_REQUEST_BYTES:
                return _git_deny(413, "request_too_large")
    except Exception:  # noqa: BLE001 — an unreadable body is malformed
        return _git_deny(400, "malformed_push")
    if not _git_broker._git_conservative("stacks.git.enabled", False, db):
        # M-4: a settings-read failure is treated as DISABLED (fail closed)
        return _git_deny_audited(db, source=creds.get("source"), stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=None, op=op, jti=jti,
                                 status=403, code="git_disabled",
                                 reason="git_disabled")
    repo = _git_policy.repo_policy(stack, alias)
    if repo is None:
        return _git_deny_audited(
            db, source=creds.get("source"), stack_id=stack_id, tenant_id=tenant_id, alias=alias,
            upstream=None, op=op, jti=jti, status=403,
            code="git_policy_denied",
            reason=("alias_unknown" if _git_policy.policy_for_stack(stack).enabled
                    else "policy_disabled"))
    if not repo.read:
        return _git_deny_audited(db, source=creds.get("source"), stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=repo.upstream, op=op,
                                 jti=jti, status=403,
                                 code="git_policy_denied", reason="read_not_allowed")
    # 12-21.REPO-ACCESS-GRANTS (§4.2): the grant ladder on the fetch side —
    # same ONE brain as info/refs and receive-pack (grant_check). The
    # upload-pack BODY is not decoded (git gzips it; forwarding UNCHANGED is
    # the contract), so the per-want branch terms bind at the advertisement
    # and at push time — the same honest posture the policy branch patterns
    # have today (they bind gate_push/merge, not the advertisement either).
    deny_code, deny_reason, gextra, _geff = _git_broker.grant_check(
        db, stack, repo, want_write=(op == "push"))
    if deny_code is not None:
        return _git_deny_audited(db, source=creds.get("source"),
                                 stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=repo.upstream, op=op,
                                 jti=jti, status=403, code=deny_code,
                                 reason=deny_reason, details_extra=gextra)
    if not _git_broker.consume_git_token_use(db, claims, "rpc"):
        return _git_deny(401, GENERIC_401, www=True)
    if not _git_broker._git_rate_ok(db, stack_id):
        return _git_deny(429, "git_rate_limited")
    if not _git_broker.acquire_slot(db, stack_id):
        return _git_deny(429, "git_concurrency_limited")
    secret = _git_broker.get_bot_credential(db, tenant_id, alias, stack=stack)
    url = _git_broker.upstream_url(db, repo.upstream, "/git-upload-pack")
    if url is None or secret is None:
        _git_broker.release_slot(stack_id)
        return _git_deny(503, "git_broker_not_configured")
    audit_row = _git_broker._audit_git_open(
        db, stack_id=stack_id, tenant_id=tenant_id, alias=alias,
        upstream=repo.upstream, op=op, jti=jti,
        remote_ip_class=(creds.get("source") or {}).get("cls"),
        ip_prefix=_git_source.ip_prefix((creds.get("source") or {}).get("ip")))
    if audit_row is None:
        _git_broker.release_slot(stack_id)
        raise HTTPException(status_code=503, detail="git_audit_unavailable")
    got = await _git_broker.open_git_upstream(
        db, method="POST", url=url, body=body,
        request_headers=dict(request.headers), secret=secret)
    if got is None:
        _git_broker.release_slot(stack_id)
        return _git_deny_audited(db, source=creds.get("source"), stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=repo.upstream, op=op,
                                 jti=jti, status=502,
                                 code="upstream_git_unavailable",
                                 reason="upstream_error")
    resp_up, client = got
    return _git_stream(db, resp_up, client, audit_row=audit_row,
                       stack_id=stack_id, tenant_id=tenant_id, alias=alias,
                       upstream=repo.upstream, op=op, jti=jti,
                       bytes_in=len(body), source=creds.get("source"))


# ---------------------------------------------------------------------------
# GIT-BROKER-PUSH-POLICY-1128 — POST .../git/{alias}.git/git-receive-pack.
# The pkt-line COMMAND SECTION is parsed BEFORE anything is forwarded
# (services/stack_git_pktline); ALL commands must pass or the whole push is
# denied and NOTHING is forwarded. A denied push answers the report-status
# body when the client asked for report-status(-v2) — git then prints
# ``! [remote rejected] <ref> (<reason>)`` — and the plain 403 ref_denied
# JSON otherwise. The audit row (refs with short oids, never a token) is
# written BEFORE the answer; a failed audit write refuses 503
# git_audit_unavailable (fail closed). A forwarded push keeps the SAME relay,
# header whitelist, credential, slot and audit handling as brief 3's read
# side (open_git_upstream_stream is that relay with a streaming body); the
# body is forwarded UNCHANGED (prefix + the rest of the client stream).
# ---------------------------------------------------------------------------

from services import stack_git_pktline as _git_pktline
from services import stack_git_quarantine as _git_quarantine

GIT_RECEIVE_PACK_RESULT_TYPE = "application/x-git-receive-pack-result"


async def _quarantine_denied(db, creds, *, stack_id, tenant_id, alias,
                             upstream, op, jti, parsed, refs, status, code,
                             reason=None, verdict=None, grant_detail=None):
    """The quarantine denial writes the audit row FIRST with the author-check
    evidence (deny_reason), fail closed, and forwards NOTHING. report-status
    body when the client asked for it, else the C7 JSON code.
    12-21.REPO-ACCESS-GRANTS (§4.5): ``grant_detail``
    ({repo_id, grant_ids, scope}) rides a GRANT-related refusal (the gate's
    path_denied) into the audit details — grant IDS only, never path
    contents, never a token."""
    src = creds.get("source") or {}
    # C11: the author-check evidence lives under details["quarantine"]; the
    # C7 result/deny_reason keys stay at the top of details.
    details = {"quarantine": {"checked": True, "mode": "enforce",
                              "author_ok": False, "commits": 0,
                              "tips": _git_quarantine._tips_of(
                                  parsed.commands)},
               "result": "denied", "deny_reason": reason or code}
    if grant_detail:
        details.update(grant_detail)
    ok = _git_broker._audit_git(
        db, event_name="stack_git_op", tenant_id=tenant_id,
        stack_id=stack_id, alias=alias, upstream=upstream, op=op,
        result="denied", deny_reason=reason or code, jti=jti, refs=refs,
        remote_ip_class=src.get("cls"),
        ip_prefix=_git_source.ip_prefix(src.get("ip")),
        details_extra=details)
    if not ok:
        raise HTTPException(status_code=503, detail="git_audit_unavailable")
    if ("report-status" in parsed.caps
            or "report-status-v2" in parsed.caps):
        denied_pairs = [(c.ref, reason or code) for c in parsed.commands]
        return Response(content=_git_pktline.build_report_status(
            denied_pairs, parsed.caps),
            media_type=GIT_RECEIVE_PACK_RESULT_TYPE)
    return _git_deny(status, code, reason)


def _git_denial_common(db, creds, *, stack_id, alias):
    """The shared denial ladder of the three proxy routes (brief 3/4): ->
    (Response or None, tenant_id, op, jti). None means the creds are good.
    GIT-BROKER-SOURCE-NET-1128: every audited denial carries the
    classifier's source (remote_ip_class + ip_prefix)."""
    if creds["denial"] == "source_not_allowed":
        return (_git_deny_audited(db, source=creds.get("source"),
                                  stack_id=stack_id, tenant_id=None,
                                  alias=alias, upstream=None, op=None, jti=None,
                                  status=403, code="source_not_allowed",
                                  reason=None), None, None, None)
    if creds["denial"] == "no_credentials":
        return (_git_deny(401, GENERIC_401, www=True), None, None, None)
    claims = creds["claims"] or {}
    stack = creds["stack"]
    tenant_id = (int(stack.tenant_id) if stack is not None else None)
    op = claims.get("op")
    jti = claims.get("jti")
    if creds["denial"] == "bad_credentials":
        return (_git_deny_audited(db, source=creds.get("source"),
                                  stack_id=stack_id, tenant_id=tenant_id,
                                  alias=alias, upstream=None, op=op, jti=jti,
                                  status=401, code=GENERIC_401,
                                  reason="bad_credentials", www=True),
                tenant_id, op, jti)
    if creds["denial"] in ("alias_invalid", "stack_not_found"):
        return (_git_deny_audited(db, source=creds.get("source"),
                                  stack_id=stack_id, tenant_id=tenant_id,
                                  alias=alias, upstream=None, op=op, jti=jti,
                                  status=404, code="stack_not_found",
                                  reason=creds["denial"]),
                tenant_id, op, jti)
    if creds["denial"] == "identity_wrong_stack":
        return (_git_deny_audited(db, source=creds.get("source"),
                                  stack_id=stack_id, tenant_id=tenant_id,
                                  alias=alias, upstream=None, op=op, jti=jti,
                                  status=403, code="identity_wrong_stack",
                                  reason="identity_wrong_stack"),
                tenant_id, op, jti)
    return (None, tenant_id, op, jti)


def _git_policy_gate(db, stack, alias, *, want_write: bool,
                     op=None, jti=None, source=None):
    """Policy gate shared by the read and push routes: -> (Response|None,
    repo, eff). ``want_write`` adds the write flag check (write_not_allowed).

    12-21.REPO-ACCESS-GRANTS (§4.2/§4.3): after the policy flags the grant
    ladder runs (ONE brain: _git_broker.grant_check) — a denial is 403
    grant_denied with the ladder context audited (§4.5); on success ``eff``
    is the resolved EffectiveAccess (None when the ladder resolved nothing —
    mode off / unlinked legacy / CE) and rides on to the branch (gate_push)
    and path (quarantine frame) terms downstream."""
    if not _git_broker._git_conservative("stacks.git.enabled", False, db):
        # M-4: a settings-read failure is treated as DISABLED (fail closed)
        return (_git_deny_audited(db, source=source, stack_id=stack_id_of(stack),
                                  tenant_id=stack.tenant_id, alias=alias,
                                  upstream=None, op=op, jti=jti,
                                  status=403, code="git_disabled",
                                  reason="git_disabled"), None, None)
    repo = _git_policy.repo_policy(stack, alias)
    if repo is None:
        return (_git_deny_audited(
            db, source=source, stack_id=stack_id_of(stack), tenant_id=stack.tenant_id,
            alias=alias, upstream=None, op=op, jti=jti, status=403,
            code="git_policy_denied",
            reason=("alias_unknown"
                    if _git_policy.policy_for_stack(stack).enabled
                    else "policy_disabled")), None, None)
    if not repo.read:
        return (_git_deny_audited(db, source=source, stack_id=stack_id_of(stack),
                                  tenant_id=stack.tenant_id, alias=alias,
                                  upstream=repo.upstream, op=op, jti=jti,
                                  status=403, code="git_policy_denied",
                                  reason="read_not_allowed"), None, None)
    if want_write and not repo.write:
        return (_git_deny_audited(db, source=source, stack_id=stack_id_of(stack),
                                  tenant_id=stack.tenant_id, alias=alias,
                                  upstream=repo.upstream, op=op, jti=jti,
                                  status=403, code="git_policy_denied",
                                  reason="write_not_allowed"), None, None)
    # 12-21.REPO-ACCESS-GRANTS: the grant ladder (design §2/§4).
    deny_code, deny_reason, gextra, eff = _git_broker.grant_check(
        db, stack, repo, want_write=want_write)
    if deny_code is not None:
        return (_git_deny_audited(db, source=source,
                                  stack_id=stack_id_of(stack),
                                  tenant_id=stack.tenant_id, alias=alias,
                                  upstream=repo.upstream, op=op, jti=jti,
                                  status=403, code=deny_code,
                                  reason=deny_reason,
                                  details_extra=gextra), None, None)
    return (None, repo, eff)


def stack_id_of(stack) -> int:  # noqa: F821 - helper below used by gates above
    return int(stack.id)


@router.post("/{stack_id}/git/{alias}.git/git-receive-pack",
             summary="git smart-HTTP git-receive-pack (brokered push)",
             response_model=None, response_class=Response)
async def stack_git_receive_pack(
        stack_id: int, alias: str, request: Request,
        db: Session = Depends(get_db),
        creds: dict = Depends(_require_stack_git_basic),
):
    """Relay one git-receive-pack request after the command-section gate.

    Order (C7): Basic creds -> policy (read/write; a fetch token here is
    refused op_not_allowed) -> token use-gate (phase ``rpc``) -> rate ->
    slot -> declared Content-Length vs the effective cap (413 push_too_large
    BEFORE the body is read) -> read AT MOST the command-section cap and
    parse (unparsable / no flush inside the cap -> 400 malformed_push,
    audited, nothing forwarded) -> ``gate_push`` (one bad command denies the
    whole push) -> report-status or 403 ref_denied on a denial -> stream the
    body UNCHANGED with a running count against the cap (over the cap: the
    upstream request is closed, the audit row says push_cap, the client sees
    a broken stream).
    """
    denied, tenant_id, op, jti = _git_denial_common(db, creds,
                                                    stack_id=stack_id, alias=alias)
    if denied is not None:
        return denied
    stack = creds["stack"]
    if op != "push":
        # C5: a "fetch" token is accepted ONLY on upload-pack.
        return _git_deny_audited(db, source=creds.get("source"),
                                 stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=None, op=op, jti=jti,
                                 status=403, code="git_policy_denied",
                                 reason="op_not_allowed")
    gated, repo, eff = _git_policy_gate(db, stack, alias, want_write=True,
                                        op=op, jti=jti, source=creds.get("source"))
    if gated is not None:
        return gated
    if not _git_broker.consume_git_token_use(db, creds["claims"], "rpc"):
        return _git_deny(401, GENERIC_401, www=True)
    if not _git_broker._git_rate_ok(db, stack_id):
        return _git_deny(429, "git_rate_limited")
    setting_max = _git_broker._git_setting_max_push_bytes(db)
    cl_header = request.headers.get("content-length")
    declared = int(cl_header) if (cl_header or "").isdigit() else None
    cap = min(setting_max, int(repo.max_push_bytes)
              ) if repo.max_push_bytes else setting_max
    if declared is not None and declared > cap:
        return _git_deny_audited(db, source=creds.get("source"),
                                 stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=repo.upstream, op=op,
                                 jti=jti, status=413,
                                 code="push_too_large",
                                 reason=None)
    # --- read ONLY the command section, then parse -------------------------
    # (GIT-BROKER-PUSH-POLICY-1128: the vault credential and the upstream URL
    # are acquired ONLY for a push that PASSED the gate — a policy denial
    # never spends a vault read and never needs the slot.)
    body_iter = request.stream()
    buf = b""
    parsed = None
    try:
        async for chunk in body_iter:
            buf += chunk
            parsed = _git_pktline.parse_receive_pack_commands(buf)
            if parsed.complete:
                break
            if len(buf) >= _git_pktline.GIT_MAX_COMMAND_SECTION_BYTES:
                parsed = None
                break
    except _git_pktline.ParseError:
        return _git_deny_audited(db, source=creds.get("source"),
                                 stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=repo.upstream, op=op,
                                 jti=jti, status=400,
                                 code="malformed_push",
                                 reason=None)
    prefix = buf[:parsed.consumed] if parsed is not None else b""
    if parsed is None or not parsed.complete:
        # no flush packet inside the command-section cap: corrupt or huge
        return _git_deny_audited(db, source=creds.get("source"),
                                 stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=repo.upstream, op=op,
                                 jti=jti, status=400,
                                 code="malformed_push",
                                 reason=None)
    # EVERYTHING already read is forwarded as-is (the pack may arrive in the
    # SAME chunk as the command section, so the bytes past the flush packet
    # live in buf, not in the remaining stream): buf + the rest, UNCHANGED.
    # 12-21.REPO-ACCESS-GRANTS (§4.3): when the ladder resolved an eff, the
    # GRANT branch terms join the per-command policy check inside gate_push.
    ok, code, reason, refs = _git_broker.gate_push(repo, parsed, cap, declared,
                                                   eff=eff)
    if not ok:
        # the WHOLE push is denied, nothing forwarded; the audit row (refs
        # with short oids) is written BEFORE the answer, fail closed. The
        # slot/vault were never taken (the gate runs first). Under grant
        # enforcement (eff) the row ALSO carries the ladder context (§4.5:
        # repo_id + grant ids + scope — the refs themselves say WHICH ref
        # failed the policy or the grant branch terms).
        gdetail = None
        if eff is not None:
            gdetail = {"repo_id": getattr(repo, "repo_id", None),
                       "grant_ids": list(eff.grant_ids), "scope": "branch"}
        if not _git_broker._audit_git(
            db, event_name="stack_git_op", tenant_id=tenant_id,
            stack_id=stack_id, alias=alias, upstream=repo.upstream, op=op,
            result="denied", deny_reason=reason, jti=jti, refs=refs,
            remote_ip_class=(creds.get("source") or {}).get("cls"),
            ip_prefix=_git_source.ip_prefix((creds.get("source") or {}).get("ip")),
            details_extra=gdetail):
            raise HTTPException(status_code=503,
                                detail="git_audit_unavailable")
        if ("report-status" in parsed.caps
                or "report-status-v2" in parsed.caps):
            denied_pairs = [(c.ref, reason) for c in parsed.commands]
            return Response(content=_git_pktline.build_report_status(
                denied_pairs, parsed.caps),
                media_type=GIT_RECEIVE_PACK_RESULT_TYPE)
        return _git_deny(403, code, reason)
    # GIT-BROKER-QUARANTINE-WIRE-1128: when enforce, the pack is HELD and
    # checked before ANY byte reaches upstream. mode off keeps the
    # PUSH-POLICY streaming path untouched (the gate is never contacted).
    def _setting(key, default):
        try:
            return _platform_settings.get_setting(key, db=db)
        except Exception:  # noqa: BLE001 — a settings failure fails closed
            return default

    mode = str(_setting("stacks.git.quarantine_mode", "enforce"))
    enforce = mode == "enforce"
    quarantine_details = None
    held_pack = None
    # 12-21.REPO-ACCESS-GRANTS (§4.3/§6): the resolved WRITE grant's path
    # terms ride to the gate ONLY when the ladder resolved an eff (mode≠off
    # + linked entry). An OLD gate image 400s unknown frame keys, so in
    # mode=off (or unlinked/CE) the frame stays byte-identical to today.
    path_scope = _git_broker.path_scope_for(eff)
    if enforce and _git_quarantine.needs_check(parsed.commands):
        try:
            verdict, held_pack = await _git_broker.quarantine_gate(
                db, stack, repo, parsed, prefix, body_iter,
                initial_pack=buf[parsed.consumed:],
                setting_max=cap, mode=mode,
                max_commits=int(_setting("stacks.git.quarantine_max_commits", 1000)),
                quarantine_timeout=int(_setting("stacks.git.quarantine_timeout_seconds", 60)),
                gate_timeout=float(_setting("stacks.git.gate_timeout_seconds", 90)),
                max_repo_bytes=int(_setting("stacks.git.gate_max_repo_bytes", 536870912)),
                upstream=repo.upstream, secret=None,
                creds_source=creds.get("source"), tenant_id=tenant_id,
                stack_id=stack_id, alias=alias, op=op, jti=jti,
                path_scope=path_scope)
        except _git_quarantine.QuarantineError as exc:
            code = exc.code
            status = 429 if code == "repo_busy" else (
                413 if code == "pack_too_large" else 503)
            detail = "git_concurrency_limited" if status == 429 else (
                "push_too_large" if status == 413 else "quarantine_unavailable")
            return await _quarantine_denied(
                db, creds, stack_id=stack_id, tenant_id=tenant_id,
                alias=alias, upstream=repo.upstream, op=op, jti=jti,
                parsed=parsed, refs=refs, status=status, code=detail,
                reason=None)
        if not verdict.ok:
            # 12-21.REPO-ACCESS-GRANTS (§4.5): the gate's path refusal
            # carries the grant context (repo id, grant IDS, scope "path")
            # into the audit row — ids only, never path contents.
            gdetail = None
            if eff is not None and verdict.reason == "path_denied":
                gdetail = {"repo_id": getattr(repo, "repo_id", None),
                           "grant_ids": list(eff.grant_ids), "scope": "path"}
            return await _quarantine_denied(
                db, creds, stack_id=stack_id, tenant_id=tenant_id,
                alias=alias, upstream=repo.upstream, op=op, jti=jti,
                parsed=parsed, refs=refs, status=403 if verdict.code == "ref_denied"
                else 400, code=verdict.code, reason=verdict.reason,
                verdict=verdict, grant_detail=gdetail)
        # C11: the author-check evidence lives under details["quarantine"],
        # tips as {ref, new_sha} objects (the merge endpoint reads this row).
        quarantine_details = {"quarantine": {
            "checked": True, "mode": mode,
            "commits": verdict.commits_checked,
            "author_ok": True,
            "tips": [{"ref": ref, "new_sha": new}
                      for ref, new in verdict.tips]}}

    # --- the push PASSED the gate: only now take the slot, the vault
    # credential and the upstream URL (a denial never spends a vault read)
    if not _git_broker.acquire_slot(db, stack_id):
        return _git_deny(429, "git_concurrency_limited")
    secret = _git_broker.get_bot_credential(db, tenant_id, alias, stack=stack)
    url = _git_broker.upstream_url(db, repo.upstream, "/git-receive-pack")
    if url is None or secret is None:
        _git_broker.release_slot(stack_id)
        return _git_deny(503, "git_broker_not_configured")
    audit_row = _git_broker._audit_git_open(
        db, stack_id=stack_id, tenant_id=tenant_id, alias=alias,
        upstream=repo.upstream, op=op, jti=jti, refs=refs,
        extra=quarantine_details,
        remote_ip_class=(creds.get("source") or {}).get("cls"),
        ip_prefix=_git_source.ip_prefix((creds.get("source") or {}).get("ip")))
    if audit_row is None:
        # FAIL CLOSED: nothing forwarded.
        _git_broker.release_slot(stack_id)
        raise HTTPException(status_code=503, detail="git_audit_unavailable")

    async def _forward():
        if held_pack is None:
            yield buf
            async for rest in body_iter:
                yield rest
        else:
            # The held pack was consumed by the gate; forward the EXACT bytes
            # the client sent (prefix + pack, byte-identical).
            yield prefix + held_pack

    got = await _git_broker.open_git_upstream_stream(
        db, method="POST", url=url, body_chunk=_forward(),
        request_headers=dict(request.headers), secret=secret, cap=cap)
    if got is None:
        _git_broker.release_slot(stack_id)
        return _git_deny_audited(db, source=creds.get("source"),
                                 stack_id=stack_id, tenant_id=tenant_id,
                                 alias=alias, upstream=repo.upstream, op=op,
                                 jti=jti, status=502,
                                 code="upstream_git_unavailable",
                                 reason="upstream_error")
    resp_up, client_up, counted = got
    return _git_stream(db, resp_up, client_up, audit_row=audit_row,
                       stack_id=stack_id, tenant_id=tenant_id, alias=alias,
                       upstream=repo.upstream, op=op, jti=jti,
                       bytes_in=None, refs=refs, counted=counted,
                       source=creds.get("source"),
                       quarantine_extra=quarantine_details)


# ---------------------------------------------------------------------------
# GIT-BROKER-MERGE-1128 — POST /v1/stacks/{stack_id}/git/{alias}/merge: MOD
# creates and merges a PR through the Gitea API with the vault bot credential
# (owner Tim 11-28 Q3 A). Policy/evidence/Gitea live in services/stack_git_merge;
# the route keeps the order and the fail-closed audit.
# ---------------------------------------------------------------------------

class GitMergeOut(BaseModel):
    """R3 response model: the merge outcome (ids only, never upstream text)."""
    result: str
    pr_number: Optional[int] = None
    head_sha: Optional[str] = None


def _merge_audit(db, *, stack_id, tenant_id, alias, upstream, result,
                 deny_reason=None, pr_number=None, head_sha=None,
                 source=None, row_id=None, update=False,
                 source_branch=None, into_branch=None,
                 requester=None, upstream_status=None,
                 upstream_message=None) -> bool:
    """ONE stack_git_merge row per merge attempt (C11 details). Written with
    result allowed BEFORE the first Gitea call (fail closed: a failed write
    refuses 503 git_audit_unavailable and NOTHING is called); updated best
    effort with pr_number/head_sha/result after. Denials write their own row.
    ``update=True`` patches the SAME row (r5-lock-ok: the merge route's own
    audit helper, same pattern as _audit_git_close)."""
    if update:
        final_details = {
            "stack_id": stack_id, "alias": alias, "repo": upstream,
            "source": source_branch, "into": into_branch,
            "pr_number": pr_number, "head_sha": head_sha,
            "result": result, "deny_reason": deny_reason,
            "requester": requester,
            # sanitised upstream text (services.stack_git_merge,
            # <= 200 chars, no secret/URL); absent when not set
            **({"upstream_status": upstream_status,
                "upstream_message": upstream_message}
               if upstream_message else {})}
        try:
            res = (db.query(models.AuditEvent)  # r5-lock-ok: merge route audit update
                   .filter(models.AuditEvent.id == int(row_id))
                   .update({"details": final_details}))
            db.commit()
            return getattr(res, "rowcount", 1) >= 1
        except Exception:  # noqa: BLE001 — best effort only
            db.rollback()
        # FIX-BROKER-MERGE-RETRY-ON-CHECKING-114: on a migrated database
        # the audit table is APPEND-ONLY (trigger audit_append_only_guard,
        # migration 20261003c: UPDATE raises feature_not_supported), so the
        # UPDATE above can never land there. Fall back to a NEW row that
        # carries the final outcome and points at the allowed row.
        try:
            db.add(models.AuditEvent(  # r5-lock-ok: merge route final row
                tenant_id=tenant_id, user_id=None,
                event_name=_git_merge.MERGE_RESULT_EVENT,
                details={**final_details, "allowed_row_id": int(row_id)}))
            db.commit()
            return True
        except Exception:  # noqa: BLE001 — best effort only
            db.rollback()
            return False
    src = source or {}
    return _git_broker._audit_git(
        db, event_name=_git_merge.MERGE_EVENT, tenant_id=tenant_id,
        stack_id=stack_id, alias=alias, upstream=upstream, op="merge",
        jti=None, result=result, deny_reason=deny_reason,
        refs=None, bytes_in=None, bytes_out=None,
        remote_ip_class=src.get("cls"),
        ip_prefix=_git_source.ip_prefix(src.get("ip")))


@router.post("/{stack_id}/git/{alias}/merge",
             summary="Create and merge a PR for a brokered repo",
             response_model=GitMergeOut)
async def stack_git_merge(
        stack_id: int, alias: str, request: Request,
        body: _git_merge.MergeRequestBody,
        db: Session = Depends(get_db),
        creds: dict = Depends(_require_stack_git_identity),
):
    """Merge ``source`` into the policy's target after the author-check
    evidence gate.

    Order (C11/C7): stack identity dependency (401 generic / 404 stack_not_
    found / 403 identity_wrong_stack / 403 source_not_allowed) -> alias
    regex (404) -> ``stacks.git.enabled`` (403 git_disabled) -> policy
    (403 git_policy_denied alias_unknown|policy_disabled, 403 merge_not_
    allowed merge_disabled|source_not_allowed|target_not_allowed|check_
    unknown) -> merge rate bucket (429 git_rate_limited) -> vault
    credential (503 git_broker_not_configured) -> ONE stack_git_merge row
    result allowed BEFORE the first Gitea call (fail closed) -> branch head
    (404 branch_not_found / 502) -> evidence (403 evidence_missing) -> find-
    or-create PR -> merge (200 merged / 409 merge_conflict|merge_head_
    changed / 502). A git broker token is NOT an identity token here: 401.
    """
    if creds["denial"] == "source_not_allowed":
        if not _merge_audit(db, stack_id=stack_id, tenant_id=None,
                            alias=alias, upstream=None, result="denied",
                            deny_reason="source_not_allowed",
                            source=creds.get("source")):
            raise HTTPException(status_code=503,
                                detail="git_audit_unavailable")
        return _git_deny(403, "source_not_allowed")
    if creds["denial"] == "identity_token_invalid":
        return _git_deny(401, GENERIC_401)
    if creds["denial"] == "stack_not_found":
        return _git_deny(404, "stack_not_found")
    if creds["denial"] == "identity_wrong_stack":
        return _git_deny(403, "identity_wrong_stack")
    stack = creds["stack"]
    tenant_id = int(stack.tenant_id)
    if not _GIT_ALIAS_RE.match(alias or ""):
        return _git_deny(404, "stack_not_found")
    if not _git_broker._git_conservative("stacks.git.enabled", False, db):
        if not _merge_audit(db, stack_id=stack_id, tenant_id=tenant_id,
                            alias=alias, upstream=None, result="denied",
                            deny_reason="git_disabled",
                            source=creds.get("source")):
            raise HTTPException(status_code=503,
                                detail="git_audit_unavailable")
        return _git_deny(403, "git_disabled")
    repo = _git_policy.repo_policy(stack, alias)
    ok, code, reason, details = _git_merge.decide_merge(
        db, stack, repo, body, settings=None)
    if not ok:
        audit_code = ("git_policy_denied"
                      if reason in ("alias_unknown", "policy_disabled")
                      else code)
        if not _merge_audit(db, stack_id=stack_id, tenant_id=tenant_id,
                            alias=alias, upstream=details.get("repo"),
                            result="denied", deny_reason=reason,
                            source=creds.get("source")):
            raise HTTPException(status_code=503,
                                detail="git_audit_unavailable")
        return _git_deny(403, audit_code, reason)
    # 12-21.REPO-ACCESS-GRANTS (§4.4): a merge moves an ALREADY-CHECKED ref,
    # so the only grant term is the effective WRITE on the linked repo —
    # branch scope was enforced at push time (gate_push) and path scope at
    # the gate (quarantine evidence this route demands). Unlinked aliases
    # follow the mode ladder (legacy_ok proceeds / enforce not_linked).
    deny_code, deny_reason, _gextra, _geff = _git_broker.grant_check(
        db, stack, repo, want_write=True)
    if deny_code is not None:
        if not _merge_audit(db, stack_id=stack_id, tenant_id=tenant_id,
                            alias=alias, upstream=repo.upstream,
                            result="denied", deny_reason=deny_reason,
                            source=creds.get("source")):
            raise HTTPException(status_code=503,
                                detail="git_audit_unavailable")
        return _git_deny(403, deny_code, deny_reason)
    if not _git_merge._merge_rate_ok(db, stack_id):
        if not _merge_audit(db, stack_id=stack_id, tenant_id=tenant_id,
                            alias=alias, upstream=repo.upstream,
                            result="denied", deny_reason="git_rate_limited",
                            source=creds.get("source")):
            raise HTTPException(status_code=503,
                                detail="git_audit_unavailable")
        return _git_deny(429, "git_rate_limited")
    secret = _git_broker.get_bot_credential(db, tenant_id, alias, stack=stack)
    api_base = _git_merge._api_base(db, repo.upstream)
    if secret is None or api_base is None:
        if not _merge_audit(db, stack_id=stack_id, tenant_id=tenant_id,
                            alias=alias, upstream=repo.upstream,
                            result="denied",
                            deny_reason="git_broker_not_configured",
                            source=creds.get("source")):
            raise HTTPException(status_code=503,
                                detail="git_audit_unavailable")
        return _git_deny(503, "git_broker_not_configured")
    # the allowed row BEFORE anything upstream is called (fail closed).
    row_id = None
    try:
        row = models.AuditEvent(
            tenant_id=tenant_id, user_id=None,
            event_name=_git_merge.MERGE_EVENT,
            details={"stack_id": stack_id, "alias": alias,
                     "repo": repo.upstream, "source": body.source,
                     "into": body.into, "pr_number": None,
                     "head_sha": None, "result": "allowed",
                     "deny_reason": None,
                     # M-6 (REVIEW-GIT-BROKER-ROUND2-1128): the requesting
                     # principal is RECORDED (the evidence row cannot be
                     # bound to it: a stack_git_op row stores ids/classes
                     # only — jti/ip_class/ip_prefix — and no principal id
                     # is shared with a stack identity token, so requester-
                     # vs-pusher cannot be compared without a new stored
                     # field; reported NOT-FIXED with that reason).
                     "requester": {"tenant_id": tenant_id,
                                   "stack_id": (creds.get("ident") or {}).get(
                                       "stack_id"),
                                   "app_id": (creds.get("ident") or {}).get(
                                       "app_id")}})
        db.add(row)
        db.commit()
        row_id = int(row.id)
    except Exception:  # noqa: BLE001 — fail closed: nothing called
        db.rollback()
        raise HTTPException(status_code=503,
                            detail="git_audit_unavailable") from None
    client = _git_merge.GiteaClient(api_base, repo.upstream, secret)
    # F-12 (FIX-BROKER-SMALL-1130): the row written with result=allowed BEFORE
    # the first Gitea call MUST carry the FINAL outcome on EVERY exit path
    # (auditors read the decision, not the outcome). The update is best-effort
    # with ONE retry (same posture as the push close: a failed final update
    # never changes the response the client already got), and an unexpected
    # raise inside run_merge still stamps result=error before it propagates.
    def _stamp(final: str, reason_, payload_):
        req = {"tenant_id": tenant_id,
               "stack_id": (creds.get("ident") or {}).get("stack_id"),
               "app_id": (creds.get("ident") or {}).get("app_id")}
        for _attempt in (1, 2):  # best-effort, retry ONCE (like the push close)
            if _merge_audit(db, stack_id=stack_id, tenant_id=tenant_id,
                            alias=alias, upstream=repo.upstream, result=final,
                            deny_reason=reason_,
                            pr_number=(payload_ or {}).get("pr_number"),
                            head_sha=(payload_ or {}).get("head_sha"),
                            source_branch=body.source, into_branch=body.into,
                            requester=req, row_id=row_id, update=True,
                            upstream_status=(payload_ or {}).get(
                                "upstream_status"),
                            upstream_message=(payload_ or {}).get(
                                "upstream_message")):
                return True
    try:
        status, code, reason, payload = await _git_merge.run_merge(
            db, stack, repo, body, settings=None, client=client)
    except Exception:  # noqa: BLE001 — stamp the row, then let the 500 happen
        _stamp("error", "merge_error", None)
        raise
    final = ("merged" if status == 200 else
             "conflict" if status in (403, 404, 409) else
             "upstream_error" if status in (502, 503) else "error")
    _stamp(final, reason, payload)
    if status == 200:
        return JSONResponse(status_code=200, content=payload)
    body_out = {"detail": code}
    if reason is not None:
        body_out["reason"] = reason
    return JSONResponse(status_code=status, content=body_out)
