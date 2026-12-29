"""GIT-BROKER-TOKEN-1128 — the git broker decision half (option B2, owner Tim
11-28): the token use-gate, the rate circuit breaker, the mint decision and
the fail-closed audit helper for the brokered git credentials routes.

The worker holds ONLY a MOD-signed ``mod-stack-git-v1`` token (<= 120 s,
aud ``stack-git:<stack_id>:<alias>``, op pinned fetch|push, jti). The REAL
upstream credential (tenant vault secret ``git_broker_<alias>``) is read
per request by the proxy routes (briefs 3-4) and never lives here, in a
module global, a response, an exception text or an audit row.

Use gate (C5, CONTRACT — DEVIATES from the design's "burn once per phase":
git protocol v2 makes a clone THREE HTTP calls and a large push may add a
probe POST, so a single-use burn would break real git; UNVERIFIED against a
live git, brief 6 proves it): ONE row per jti in ``stack_git_token_uses``
with per-phase counters. ``consume_git_token_use`` inserts the row if absent
(a unique-violation race is fine: IntegrityError -> rollback) and then runs
ONE atomic UPDATE ... SET <phase>_uses = <phase>_uses + 1 WHERE ... <phase>_uses
< limit — True iff rowcount == 1, so two concurrent spenders can never both
pass the limit. Limits are module constants (NOT settings): info_refs <= 2,
rpc <= 6. A refused use is a 401 at the route.

Audit (C6): event names ``stack_git_token`` (every mint attempt),
``stack_git_op`` (every proxied op, briefs 3-4), ``stack_git_policy_set``
(brief 1). Details carry ids and classes ONLY — never a token, header or
credential. FAIL CLOSED: a failed audit write returns False and the route
refuses 503 ``git_audit_unavailable``, forwarding nothing.
"""
from __future__ import annotations

import logging
import os
import threading
import re
import time
from typing import Optional, Tuple

from sqlalchemy import func as sa_func
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import httpx
import models
from services import platform_settings as _platform_settings
from services import stack_git_policy as _git_policy
from services import stack_git_pktline as _git_pktline
from services import stack_git_quarantine as _git_quarantine

# 12-21.REPO-ACCESS-GRANTS (design §4): the grants brain is PAID-ONLY
# (open-core manifest deny, registry git-repo-grants) while THIS module ships
# in CE. The import rides a PAID-ONLY block (the paid-symbol gate keeps the
# module name out of CE text) behind a try/except ImportError so the
# source-tree lazy-import scanner sees a guarded import: CE strips this whole
# block and _grants stays None, so every checkpoint below short-circuits to
# today's behaviour (the mode ladder can never tighten CE, and CE never
# grants: fail-safe in both directions). In a PAID build the module is always
# present, so the import binds it and enforcement runs unchanged.
_grants = None  # CE sentinel: the grants brain is paid-only, absent on CE

logger = logging.getLogger(__name__)

GIT_TOKEN_MAX_INFO_REFS_USES = 2  # CONTRACT constant, not a setting
GIT_TOKEN_MAX_RPC_USES = 6        # CONTRACT constant, not a setting

GENERIC_401 = "Invalid credentials"


def consume_git_token_use(db, claims, phase: str) -> bool:
    """Burn ONE use of a git token's jti for ``phase`` ("info_refs" or "rpc").

    Insert-if-absent (race-safe: the loser's IntegrityError rolls back and
    the UPDATE below finds the winner's row), then ONE atomic UPDATE with
    the ``< limit`` guard; True iff rowcount == 1. Never touches the token
    itself — ``claims`` are the verified payload (jti, ids)."""
    if phase not in ("info_refs", "rpc"):
        return False
    try:
        stack_id = int(claims.get("stack_id"))
        tenant_id = int(claims.get("tenant_id"))
    except (TypeError, ValueError):
        return False
    jti = str(claims.get("jti") or "")
    if not jti or stack_id < 0:
        return False
    limit = (GIT_TOKEN_MAX_INFO_REFS_USES
             if phase == "info_refs" else GIT_TOKEN_MAX_RPC_USES)
    try:
        db.add(models.StackGitTokenUse(
            tenant_id=tenant_id, stack_id=stack_id, jti=jti[:64],
            alias=str(claims.get("alias") or "")[:32],
            op=str(claims.get("op") or "")[:8],
            info_refs_uses=0, rpc_uses=0))
        db.commit()
    except IntegrityError:
        # another concurrent spender already created this row: fine.
        db.rollback()
    col = (models.StackGitTokenUse.info_refs_uses
           if phase == "info_refs" else models.StackGitTokenUse.rpc_uses)
    stmt = (sa_update(models.StackGitTokenUse)
            .where(models.StackGitTokenUse.stack_id == stack_id,
                   models.StackGitTokenUse.jti == jti[:64],
                   col < limit)
            .values(**{f"{phase}_uses": col + 1,
                       "last_used_at": sa_func.now()}))
    try:
        res = db.execute(stmt)
        db.commit()
    except IntegrityError:
        db.rollback()
        return False
    return getattr(res, "rowcount", 0) == 1


# GIT-BROKER-REVIEW-A1-1128 (M-4): ONE conservative settings read for every
# git-broker limit. A settings-read failure must NEVER fall back to the
# permissive default: ``stacks.git.enabled`` fails CLOSED (treat as disabled)
# and the numeric circuit breakers use min(default, last known good value),
# so a transient settings outage can never re-enable a disabled breaker or
# raise a limit above its default.
_GIT_SETTING_LAST: dict = {}


def _git_conservative(name: str, default, db):
    """Read a git-broker setting, remembering the last known good value.

    On a settings-read failure: ``stacks.git.enabled`` -> False (fail closed:
    an outage never re-enables the git breaker); the numeric limits
    (``stacks.git.rate_per_min_per_stack`` default 30,
    ``stacks.git.max_concurrent_per_stack`` default 2,
    ``stacks.git.max_response_bytes`` default 2147483648) ->
    min(default, last known good) — never higher than the default."""
    try:
        val = _platform_settings.get_setting(name, db=db)
        out = (val is True) if name == "stacks.git.enabled" else int(val)
        _GIT_SETTING_LAST[name] = out
        return out
    except Exception:  # noqa: BLE001 — settings read failure: fail closed
        if name == "stacks.git.enabled":
            return False
        last = _GIT_SETTING_LAST.get(name)
        return default if last is None else min(default, last)


def _shared_rate_ok(kind: str, stack_id: int, per_stack: int) -> bool:
    """The cross-worker half of the bucket: ONE sliding window per
    (kind, stack) in the shared Valkey/Redis every worker already talks to
    (``utils.rate_limiter``'s REDIS_URL seam, so tests can patch that one
    function). Returns None when Redis is unreachable, so the caller falls
    back to the in-process bucket — the fail-OPEN posture of GSEC R-083:
    availability over throttle, a degraded cache must never wedge the
    broker. The key carries NO boot token on purpose: the window is 60 s
    and self-expiring, so a restart simply keeps counting the same minute
    (a per-process token would put every worker back in its own bucket,
    which is the bug being fixed)."""
    try:
        from utils.rate_limiter import _get_redis
        r = _get_redis()
    except Exception:  # noqa: BLE001 — no redis seam at all
        return None
    if r is None:
        return None
    try:
        now = time.time()
        key = f"mod:gitrate:{kind}:{int(stack_id)}"
        pipe = r.pipeline()
        pipe.zremrangebyscore(key, 0, now - 60.0)
        # the member is unique per CALL (pid + a counter), never per
        # timestamp: two workers can call inside the same microsecond.
        member = f"{now}:{os.getpid()}:{time.monotonic_ns()}"
        pipe.zadd(key, {member: now})
        pipe.zcard(key)
        pipe.expire(key, 70)
        count = pipe.execute()[2]
        return int(count) <= int(per_stack)
    except Exception:  # noqa: BLE001 — a redis error must not break the route
        return None


def _git_rate_ok(db, stack_id: int) -> bool:
    """The circuit-breaker limit ``stacks.git.rate_per_min_per_stack`` (C4)
    enforced ACROSS the uvicorn worker pool (F-9), not per process.

    ``check_api_rate_limits`` keys on tenant/plan/api-key only, so a small
    bucket lives here (same shape as stack_obo._rate_ok). Generous default,
    admin-tunable; NOT a product quantity cap.

    F-9 (FIX-BROKER-SMALL-1130): the old bucket was a module dict, so with
    ``uvicorn --workers 15`` each worker counted only its own ~1/15 of the
    traffic and 34 mints inside a minute all answered 200. The shared
    Redis window is authoritative when the cache is reachable; the in-
    process dict stays as the fallback (tests, no-cache deploys)."""
    per_stack = _git_conservative("stacks.git.rate_per_min_per_stack", 30, db)
    if per_stack <= 0:
        per_stack = 30
    shared = _shared_rate_ok("git", stack_id, per_stack)
    if shared is not None:
        return shared
    now = time.monotonic()
    with _GIT_BUCKET_LOCK:
        dq = _GIT_BUCKET.setdefault(("git", stack_id), [])
        while dq and now - dq[0] > 60.0:
            dq.pop(0)
        if len(dq) >= per_stack:
            return False
        dq.append(now)
    return True


_GIT_BUCKET_LOCK = threading.Lock()
_GIT_BUCKET: dict = {}

# F-9: unique per PROCESSES boot (uvicorn spawns a worker, it does not fork
# it, so every worker computes its own token). Namespaces the shared Redis
# window so a restart starts a fresh minute instead of inheriting a full one.
_GIT_BOOT_TOKEN = f"{os.getpid()}-{int(time.time())}"


# ---------------------------------------------------------------------------
# 12-21.REPO-ACCESS-GRANTS (design §2/§4) — the mode ladder + grant check
# EVERY broker checkpoint shares. ONE brain: decide_token, the proxy routes'
# policy gates and the merge route all call grant_check below; the resolved
# EffectiveAccess rides along for the branch (gate_push) and path (gate
# frame) terms.
# ---------------------------------------------------------------------------
def _linked_repo(db, tenant_id: Optional[int], repo_entry):
    """The LIVE, same-tenant registry row a policy entry is linked to
    (design §1.3), or None (unlinked entry / CE without the registry / a
    deleted-or-foreign repo). CE-safe: models.GitRepo is PAID-ONLY, so a
    missing attribute reads as "no registry, nothing linked"."""
    rid = getattr(repo_entry, "repo_id", None)
    repo_model = getattr(models, "GitRepo", None)
    if rid is None or repo_model is None or tenant_id is None:
        return None
    try:
        return (db.query(repo_model)
                .filter(repo_model.id == int(rid),
                        repo_model.tenant_id == int(tenant_id),
                        repo_model.deleted_at.is_(None)).first())
    except Exception:  # noqa: BLE001 — a DB failure reads as "not linked"
        # and the ladder below fails CLOSED (grant_denied) for mode!=off.
        logger.warning("git broker linked-repo lookup failed (tenant=%s)",
                       tenant_id)
        return None


def grant_check(db, stack, repo_entry, *, want_write: bool):
    """The grant ladder for ONE policy entry (design §2 mode ladder, §4.1).

    -> (deny_code, deny_reason, details_extra, eff):
      * deny_code None  -> proceed. details_extra carries the audit context
        (repo_id / grant_ids / scope / grant_mode) for the caller's audit
        row; eff is the resolved EffectiveAccess (None when the ladder did
        not resolve one — mode off, unlinked-legacy_ok, CE).
      * deny_code set   -> 403 deny_code with deny_reason; details_extra
        carries {repo_id?, grant_ids?, scope} for the audited denial.

    Ladder (mode=the platform grants-mode setting, fail-closed off):
      off        -> no grant check at all (byte-identical legacy behaviour);
      legacy_ok  -> linked entry: effective read/write required; UNLINKED
                    alias proceeds, flagged (grant_unlinked) for the audit;
      enforce    -> linked entry: effective read/write required; UNLINKED
                    alias -> grant_denied/not_linked.
    A linked entry whose repo row is gone/foreign/deleted fails CLOSED in
    every mode!=off (grant_denied/repo_not_live) — the link is stale and
    the grants cannot resolve (design §1.3 read-path rule)."""
    if _grants is None:
        return (None, None, None, None)  # CE: no grants layer, ever
    m = _grants.mode(db)
    if m == "off":
        return (None, None, None, None)
    rid = getattr(repo_entry, "repo_id", None)
    if rid is None:
        if m == "enforce":
            return ("grant_denied", "not_linked", {"scope": "link"}, None)
        # legacy_ok: today's behaviour + the visibility flag (design §2).
        return (None, None, {"grant_mode": m, "grant_unlinked": True}, None)
    repo_row = _linked_repo(db, stack.tenant_id if stack is not None else None,
                            repo_entry)
    if repo_row is None:
        return ("grant_denied", "repo_not_live",
                {"repo_id": int(rid), "scope": "link"}, None)
    eff = _grants.effective_for(db, stack, repo_row,
                                "write" if want_write else "read")
    scope = "write" if want_write else "read"
    have = eff.write if want_write else eff.read
    if not have:
        return ("grant_denied", "no_grant",
                {"repo_id": int(rid), "grant_ids": list(eff.grant_ids),
                 "scope": scope}, eff)
    return (None, None,
            {"repo_id": int(rid), "grant_ids": list(eff.grant_ids),
             "grant_mode": m, "scope": scope}, eff)


def path_scope_for(eff) -> Optional[dict]:
    """The QUARANTINE FRAME path keys for a push (design §4.3/§6): ONLY
    constraining sets are sent (a None allow / empty deny stays ABSENT —
    the gate's default is unconstrained, and an OLD gate 400s unknown keys,
    so nothing is ever sent unless mode!=off resolved an eff). -> dict with
    keys path_allow/path_deny, or None when no path terms apply."""
    if eff is None:
        return None
    out: dict = {}
    if eff.paths_allow is not None:
        out["path_allow"] = list(eff.paths_allow)
    if eff.paths_deny:
        out["path_deny"] = list(eff.paths_deny)
    return out or None


def decide_token(db, stack, alias: str,
                 op: str) -> Tuple[bool, int, str, Optional[str]]:
    """The mint decision (C7 codes): -> (ok, status, code, reason).

    Order: ``stacks.git.enabled`` (403 git_disabled) -> upstream host set
    (503 git_broker_not_configured; the CE default is empty and the broker
    refuses until an admin sets it, never a fallback) -> the per-stack
    policy (repo_policy None: policy_disabled or alias_unknown) -> read/
    write flags (fetch needs read; push needs read AND write; reason
    write_not_allowed). Policy reads go through services/stack_git_policy
    (default deny, corrupt blob reads as disabled)."""
    if not _git_conservative("stacks.git.enabled", False, db):
        # M-4: a settings-read failure is treated as DISABLED (fail closed)
        return (False, 403, "git_disabled", None)
    try:
        host = _platform_settings.get_setting(
            "stacks.git.upstream_host", db=db)
    except Exception:  # noqa: BLE001
        host = ""
    if not isinstance(host, str) or not host:
        return (False, 503, "git_broker_not_configured", None)
    repo = _git_policy.repo_policy(stack, alias)
    if repo is None:
        enabled = _git_policy.policy_for_stack(stack).enabled
        return (False, 403, "git_policy_denied",
                "alias_unknown" if enabled else "policy_disabled")
    if op == "fetch":
        if not repo.read:
            return (False, 403, "git_policy_denied", "read_not_allowed")
    elif op == "push":
        if not repo.read:
            return (False, 403, "git_policy_denied", "read_not_allowed")
        if not repo.write:
            return (False, 403, "git_policy_denied", "write_not_allowed")
    else:
        return (False, 403, "git_policy_denied", "op_not_allowed")
    return (True, 200, "", None)


def _audit_git(db, *, event_name: str, tenant_id: Optional[int],
               stack_id: Optional[int], alias: Optional[str],
               upstream: Optional[str], op: Optional[str],
               result: str, deny_reason: Optional[str] = None,
               jti: Optional[str] = None, refs: Optional[list] = None,
               bytes_in: Optional[int] = None,
               bytes_out: Optional[int] = None,
               user_id: Optional[int] = None,
               remote_ip_class: Optional[str] = None,
               ip_prefix: Optional[str] = None,
               details_extra: Optional[dict] = None) -> bool:
    """C6 audit row (C7 details shape). Returns False when the write FAILED
    — the route then refuses 503 ``git_audit_unavailable`` and returns/
    forwards NOTHING (fail closed, same rule as stack_obo._audit). Details
    carry ids and classes only: never a token, header or credential.

    GIT-BROKER-SOURCE-NET-1128: ``remote_ip_class`` replaces the old constant
    "stack" with the class services/stack_git_source.py computed for THIS
    call (stack|edge|public|other; "unknown" when the caller did not
    classify). ``ip_prefix`` is the /24 (v4) or /48 (v6) prefix ONLY — the
    full address never enters an audit row."""
    try:
        db.add(models.AuditEvent(
            tenant_id=tenant_id, user_id=user_id,
            event_name=event_name,
            details={
                "stack_id": stack_id, "alias": alias,
                "repo": upstream, "op": op,
                "refs": refs or [],
                "result": result, "deny_reason": deny_reason,
                "bytes_in": bytes_in, "bytes_out": bytes_out,
                "jti": jti,
                "remote_ip_class": remote_ip_class or "unknown",
                "ip_prefix": ip_prefix,
                **(details_extra or {}),
            },
        ))
        db.commit()
        return True
    except Exception:  # noqa: BLE001 — the caller decides (fail closed)
        db.rollback()
        return False


# ---------------------------------------------------------------------------
# GIT-BROKER-PROXY-READ-1128 — the streaming read side (info/refs +
# git-upload-pack). The worker's 120 s mod-stack-git-v1 token is verified by
# the ROUTER; everything here decides where the request goes, attaches the
# REAL credential (tenant vault secret git_broker_<alias>) server-side, and
# relays the upstream git smart-HTTP response.
# ---------------------------------------------------------------------------

GIT_UPSTREAM_SUFFIXES = ("/info/refs", "/git-upload-pack",
                         "/git-receive-pack")  # fixed set, never request input
GIT_MAX_UPLOAD_PACK_REQUEST_BYTES = 8 * 1024 * 1024  # request-body cap (brief 3)
_UPSTREAM_HOST_RE = r"^[A-Za-z0-9.-]+(:[0-9]{1,5})?$"


def _git_host_ok(host: str) -> bool:
    """C4/C7: the upstream host comes ONLY from the platform setting
    ``stacks.git.upstream_host``. An empty value or anything that is not a
    bare host[:port] (scheme, path, '@', whitespace, port-only) is NOT
    configured: the broker answers 503 git_broker_not_configured and never
    falls back to anything. No hostname literal ships in this source."""
    if not isinstance(host, str) or not host:
        return False
    # FIX-GIT-BROKER-REVIEW-A2-1128 (L-2): fullmatch, not match — `$` in a
    # regex accepts a trailing newline, so "evil.com\n" used to pass and the
    # newline spliced straight into the upstream URL (SSRF/param smuggling
    # on the outbound request).
    if not re.fullmatch(_UPSTREAM_HOST_RE, host):
        return False
    if host.startswith(":") or "." not in host.split(":")[0]:
        return False
    return True


def _git_upstream_base(db, upstream: str):
    """The validated repo base ``https://<host>/<owner>/<repo>.git`` — the
    ONLY place the upstream URL is built (never from request input)."""
    try:
        host = _platform_settings.get_setting("stacks.git.upstream_host", db=db)
    except Exception:  # noqa: BLE001 — settings read failure = not configured
        return None
    if not _git_host_ok(host if isinstance(host, str) else ""):
        return None
    if ".." in upstream or "%" in upstream or "\\" in upstream:
        return None
    return f"https://{host}/{upstream}.git"


def upstream_base_url_fn(db, upstream: str):
    """The repo base for the protocol-v2 priming hop (the caller appends the
    fixed /info/refs and /git-upload-pack paths itself)."""
    return _git_upstream_base(db, upstream)


def upstream_url(db, upstream: str, suffix: str):
    """Absolute upstream URL for one git smart-HTTP endpoint:
    ``https://<stacks.git.upstream_host>/<upstream>.git<suffix>`` built ONLY
    from the policy's validated ``owner/repo`` value and a suffix from the
    fixed set above — never from request input. -> str or None (not
    configured / bad suffix)."""
    if suffix not in GIT_UPSTREAM_SUFFIXES:
        return None
    base = _git_upstream_base(db, upstream)
    return None if base is None else base + suffix


def get_bot_credential(db, tenant_id: int, alias: str, *, stack=None):
    """C8 + 12-21.REPO-ACCESS-GRANTS (§5.5): the broker credential, read PER
    REQUEST. Never cached in a module global, never logged, never returned in
    a response or an exception text.

    Resolution order: (1) when `stack` is given and the stack's policy entry
    for `alias` is LINKED to a live registry row, the repo's kind='git' DOOR
    secret is decrypted (tenant-scoped) — door token rotation (Edit repo)
    immediately feeds brokered access; the bridge creates NO git_broker_*
    secret at all. A linked entry whose secret read fails or whose secret row
    is gone fails CLOSED (None -> 503): it never silently falls back to a
    legacy secret. (2) no link (or no stack context) -> the legacy tenant
    vault secret ``git_broker_<alias>``, unchanged. Vault errors in either
    branch fail closed (None -> the route maps to 503
    git_broker_not_configured)."""
    from crud import secret_cud
    if stack is not None:
        entry = _git_policy.repo_policy(stack, alias)
        repo_row = (_linked_repo(db, tenant_id, entry)
                    if entry is not None else None)
        if repo_row is not None:
            try:
                return secret_cud.get_decrypted_secret(
                    db, repo_row.secret_id, tenant_id)
            except Exception:  # noqa: BLE001 — VaultError = not configured
                logger.warning(
                    "git broker linked-repo secret read failed "
                    "(tenant=%s repo_id=%s)", tenant_id, repo_row.id)
                return None
    name = f"git_broker_{alias}"
    try:
        return secret_cud.get_decrypted_secret_by_name(db, name, tenant_id)
    except Exception:  # noqa: BLE001 — VaultError (and anything else) = not configured
        logger.warning("git broker vault read failed (tenant=%s alias=%s)",
                       tenant_id, alias)
        return None


def resolve_stack_for_git(db, stack_id: int, tenant_id: int):
    """The stack row from the TOKEN's tenant (the proxy routes carry no
    bearer identity, so the tenant comes from the verified git token's
    claims). A foreign tenant's stack id is invisible -> the route 404s
    (no existence oracle); a torn_down stack is not found. ->
    (stack_or_None, policy_or_None); the policy is RE-READ from the DB on
    every call so a policy disabled after minting takes effect at once."""
    # r5-lock-ok: broker-side stack resolution for the git proxy routes
    # (dedicated Basic-auth path, same shape as stack_git._require_stack_git_identity)
    stack = (db.query(models.PersistentStack)
             .filter(models.PersistentStack.id == int(stack_id),
                     models.PersistentStack.tenant_id == int(tenant_id))
             .first())
    if stack is None or getattr(stack, "status", None) == "torn_down":
        return (None, None)
    return (stack, _git_policy.policy_for_stack(stack))


def _upstream_client():
    """The streaming upstream client (tests monkeypatch THIS with a
    MockTransport client: no real git server, no network). follow_redirects
    False (git is told http.followRedirects=false), trust_env False (no
    proxies from env), connect 10 s / read 60 s / write 60 s."""
    return httpx.AsyncClient(
        follow_redirects=False, trust_env=False,
        timeout=httpx.Timeout(60.0, connect=10.0, read=60.0, write=60.0))


_GIT_SLOT_LOCK = threading.Lock()
_GIT_SLOTS: dict = {}


def acquire_slot(db, stack_id: int) -> bool:
    """Per-stack concurrency circuit breaker (C4
    ``stacks.git.max_concurrent_per_stack``): True when a slot was taken,
    False = 429 git_concurrency_limited at the route."""
    limit = _git_conservative("stacks.git.max_concurrent_per_stack", 2, db)
    if limit <= 0:
        limit = 2
    with _GIT_SLOT_LOCK:
        n = _GIT_SLOTS.get(int(stack_id), 0)
        if n >= limit:
            return False
        _GIT_SLOTS[int(stack_id)] = n + 1
    return True


def release_slot(stack_id: int) -> None:
    """Release ONE slot (called in a finally, so a client disconnect still
    frees it)."""
    with _GIT_SLOT_LOCK:
        n = _GIT_SLOTS.get(int(stack_id), 0)
        if n > 1:
            _GIT_SLOTS[int(stack_id)] = n - 1
        else:
            _GIT_SLOTS.pop(int(stack_id), None)


async def open_git_upstream(db, *, method: str, url: str, body: bytes,
                            request_headers: dict, secret: str):
    """The streaming relay. Sends to the upstream with stream=True and
    forwards a WHITELIST of the client's request headers (Content-Type,
    Content-Encoding, Git-Protocol, Accept — never Authorization, Cookie,
    Host, X-Forwarded-*, Accept-Encoding), then attaches the bot
    credential as HTTP Basic mod-bot:<secret> (the client's OWN
    Authorization never reaches upstream). ->
    (httpx.Response streaming, client) — the CALLER closes the response
    (and the client) when the stream ends; or None on ConnectError/
    Timeout/5xx/401/403/404 (the route maps those to 502
    upstream_git_unavailable and never leaks the upstream status or body).
    """
    fwd = {}
    for key, val in (request_headers or {}).items():
        if key.lower() in _GIT_FORWARD_REQUEST_HEADERS:
            fwd[key] = val
    # The bot credential (C8): HTTP Basic mod-bot:<vault secret>, attached
    # SERVER-side here — the client's own Authorization header is NOT in the
    # whitelist above, so it can never reach upstream.
    import base64
    fwd["Authorization"] = ("Basic " + base64.b64encode(
        f"mod-bot:{secret}".encode()).decode())
    client = _upstream_client()
    try:
        req = client.build_request(method, url, content=body or b"",
                                   headers=fwd)
        resp = await client.send(  # ssrf-ok: host from platform setting stacks.git.upstream_host
            # (validated bare host[:port]), path from the policy alias — never
            # from request input.
            req, stream=True)
    except (httpx.ConnectError, httpx.TimeoutException,
            httpx.TransportError):
        await _aclient_close(client)
        return None
    if resp.status_code in (401, 403, 404) or resp.status_code >= 500:
        await resp.aclose()
        await _aclient_close(client)
        return None
    return (resp, client)


_GIT_FORWARD_REQUEST_HEADERS = frozenset(
    {"content-type", "content-encoding", "git-protocol", "accept"})
_GIT_FORWARD_RESPONSE_HEADERS = ("Content-Type", "Cache-Control",
                                 "Expires", "Pragma")  # never Set-Cookie / WWW-Authenticate


async def _aclient_close(client) -> None:
    try:
        await client.aclose()
    except Exception:  # noqa: BLE001 — best effort
        pass


def _audit_git_open(db, *, stack_id, tenant_id, alias, upstream, op, jti,
                    refs=None, extra=None,
                    remote_ip_class: Optional[str] = None,
                    ip_prefix: Optional[str] = None):
    """ONE stack_git_op row with result ``allowed`` written BEFORE anything
    is forwarded (C6): a failed write returns None and the route refuses
    503 git_audit_unavailable and forwards NOTHING (fail closed). -> the
    row id, so the stream's final update touches the SAME row.
    remote_ip_class/ip_prefix come from services/stack_git_source.py
    (GIT-BROKER-SOURCE-NET-1128)."""
    try:
        row = models.AuditEvent(
            tenant_id=tenant_id, user_id=None, event_name="stack_git_op",
            details={"stack_id": stack_id, "alias": alias, "repo": upstream,
                     "op": op, "refs": list(refs or []), "result": "allowed",
                     "deny_reason": None, "bytes_in": None, "bytes_out": None,
                     "jti": jti,
                     "remote_ip_class": remote_ip_class or "unknown",
                     "ip_prefix": ip_prefix,
                     **(extra or {})})
        db.add(row)
        db.commit()
        return int(row.id)
    except Exception:  # noqa: BLE001 — the caller refuses (fail closed)
        db.rollback()
        return None


def _audit_git_close(db, *, row_id, stack_id, tenant_id, alias, upstream,
                     op, jti, result: str, bytes_in, bytes_out,
                     refs=None,
                     remote_ip_class: Optional[str] = None,
                     ip_prefix: Optional[str] = None,
                     extra: Optional[dict] = None) -> bool:
    """Best-effort final update of the SAME row's details once the stream
    ends (result ok|upstream_error|upstream_denied|response_cap|aborted).
    A failure here is logged WITHOUT details and never changes the
    response the client already got. The source class/prefix written at
    open time are carried through unchanged."""
    if row_id is None:
        return False
    try:
        res = (db.query(models.AuditEvent)
               .filter(models.AuditEvent.id == int(row_id))
               .update({"details": {"stack_id": stack_id, "alias": alias,
                                    "repo": upstream, "op": op,
                                    "refs": list(refs or []),
                                    "result": result, "deny_reason": None,
                                    "bytes_in": bytes_in,
                                    "bytes_out": bytes_out,
                                    "jti": jti,
                                    "remote_ip_class": remote_ip_class or "unknown",
                                    "ip_prefix": ip_prefix,
                                    **(extra or {})}}))
        db.commit()
        return getattr(res, "rowcount", 1) >= 1
    except Exception:  # noqa: BLE001 - best effort only
        db.rollback()
        logger.warning("git broker audit final update failed (stack=%s op=%s)",
                       stack_id, op)
        return False


# ---------------------------------------------------------------------------
# GIT-BROKER-PUSH-POLICY-1128 — the push gate + the receive-pack relay. The
# command section is parsed BEFORE anything is forwarded (services/stack_git_pktline);
# ALL commands must pass or the whole push is denied (atomic by construction,
# nothing forwarded). The body is then forwarded UNCHANGED: the prefix up to
# the flush packet plus the rest of the client stream, counted against the
# effective cap = min(policy max_push_bytes, setting stacks.git.max_push_bytes).
# ---------------------------------------------------------------------------

GIT_RECEIVE_PACK_CONTENT_TYPE = "application/x-git-receive-pack-request"


def _git_setting_max_push_bytes(db) -> int:
    try:
        cap = int(_platform_settings.get_setting(
            "stacks.git.max_push_bytes", db=db))
    except Exception:  # noqa: BLE001 — settings read failure keeps default
        cap = 52428800
    if cap <= 0:
        cap = 52428800
    return cap


def gate_push(repo, parsed, setting_max: int, content_length, *, eff=None):
    """The push decision (WORK item 2): -> (ok, code, reason, refs_for_audit).

    Per command IN ORDER: a delete (new is a zero oid) is denied
    ``delete_not_allowed`` unless the repo allows deletes (then the refname
    still goes through ``ref_allowed``); a ``refs/tags/`` ref is denied
    ``tag_not_allowed`` unless ``allow_tags``; everything else goes through
    ``ref_allowed`` (reasons branch_not_allowed / branch_denied /
    non_branch_ref). ONE bad command denies the WHOLE push. A declared
    Content-Length above the effective cap -> (False, 413, push_too_large)
    BEFORE the body is read. refs_for_audit always carries
    {ref, old_short, new_short} for every command, even on a denial.

    12-21.REPO-ACCESS-GRANTS (§3.3/§4.3): ``eff`` (the ladder-resolved
    EffectiveAccess, None when grants do not apply) adds the GRANT branch
    terms per command — the same matcher family (reasons join the
    branch_not_allowed/branch_denied vocabulary; the route's audit row
    carries the grant context)."""
    cap = setting_max
    if repo.max_push_bytes:
        cap = min(cap, int(repo.max_push_bytes))
    refs = [{"ref": c.ref, "old_short": _git_pktline.short_oid(c.old),
             "new_short": _git_pktline.short_oid(c.new)}
            for c in parsed.commands]
    if content_length is not None and int(content_length) > cap:
        return (False, "push_too_large", None, refs)
    for c in parsed.commands:
        if _git_pktline._is_zero_oid(c.new):
            if not repo.allow_delete:
                return (False, "ref_denied", "delete_not_allowed", refs)
        ok, reason = _git_policy.ref_allowed(repo, c.ref)
        if not ok:
            return (False, "ref_denied", reason, refs)
        if eff is not None:
            g_ok, g_reason = _grants.ref_allowed(eff, c.ref)
            if not g_ok:
                return (False, "ref_denied", g_reason, refs)
    return (True, "", None, refs)


async def open_git_upstream_stream(db, *, method: str, url: str,
                                   body_chunk, request_headers: dict,
                                   secret: str, cap: int):
    """Streaming variant of ``open_git_upstream`` for the receive-pack relay:
    the body is an ASYNC BYTE ITERATOR (the command-section prefix, then the
    rest of the client stream) counted against ``cap``; over the cap the
    iterator stops and the upstream request is closed by the caller (audit
    result push_cap; the client sees a broken stream — documented). ->
    (response, client, bytes_in) or None (never leaks upstream status/body)."""
    fwd = {}
    for key, val in (request_headers or {}).items():
        if key.lower() in _GIT_FORWARD_REQUEST_HEADERS:
            fwd[key] = val
    import base64
    fwd["Authorization"] = ("Basic " + base64.b64encode(
        f"mod-bot:{secret}".encode()).decode())
    client = _upstream_client()
    # The running count happens HERE: the async iterator is drained with a
    # cap (httpx's own async-content wrapper needs an event loop it can drive,
    # which it cannot from inside a route handler on the SAME loop), and the
    # capped bytes are handed to the SAME relay as brief 3. Over the cap the
    # iterator stops: the upstream receives the TRUNCATED body (a broken
    # stream for git), the audit row says push_cap.
    chunks = []
    counted = {"n": 0, "over": False}
    async for chunk in body_chunk:
        counted["n"] += len(chunk)
        if counted["n"] > cap:
            counted["over"] = True
            break
        chunks.append(chunk)
    body = b"".join(chunks)
    try:
        req = client.build_request(method, url, content=body,
                                   headers=fwd)
        resp = await client.send(  # ssrf-ok: host from platform setting stacks.git.upstream_host
            # (validated bare host[:port]), path from the policy alias — never
            # from request input.
            req, stream=True)
    except (httpx.ConnectError, httpx.TimeoutException,
            httpx.TransportError):
        await _aclient_close(client)
        return None
    if resp.status_code in (401, 403, 404) or resp.status_code >= 500:
        await resp.aclose()
        await _aclient_close(client)
        return None
    return (resp, client, counted)


# ---------------------------------------------------------------------------
# GIT-BROKER-QUARANTINE-WIRE-1128: the enforced push path. The pack is HELD
# (spooled memory <= 8 MiB, else a tempfile 0600 removed in finally) so it
# can be checked BEFORE ANY byte is forwarded upstream. Prime from the
# upstream with the bot credential in the API ONLY; the gate never gets it.
# ---------------------------------------------------------------------------

import asyncio  # noqa: E402 - added at the bottom, module import is fine
import tempfile  # noqa: E402


def _gate_setting(db, key: str, default):
    try:
        return _platform_settings.get_setting(key, db=db)
    except Exception:  # noqa: BLE001 — a settings failure fails closed
        return default


def get_gate_client(db) -> _git_quarantine.GateClient:
    """App-level seam: tests monkeypatch this to inject a MockTransport gate
    client. The URL/timeout come from platform settings, never from a request.
    """
    url = _gate_setting(db, "stacks.git.gate_url", "http://git-gate:8099")
    timeout = _gate_setting(db, "stacks.git.gate_timeout_seconds", 90)
    key_file = _gate_setting(db, "stacks.git.gate_key_file",
                             _git_quarantine._GATE_KEY_FILE_DEFAULT)
    return _git_quarantine.GateClient(
        str(url), timeout=float(timeout), key_file=str(key_file))


_QUARANTINE_LOCK = asyncio.Lock()
_QUARANTINE_LOCKS: dict = {}
_PRIMED_AT: dict = {}
# M-2: the upstream ref tips that the cached prime was built from. A changed
# tip invalidates the reuse window even when it has not expired.
_PRIMED_TIPS: dict = {}
# How long a second push on the SAME repo waits for the per-repo lock before
# the gate reports 429 git_concurrency_limited (tests shorten this).
_REPO_LOCK_WAIT_SECONDS = 30.0


def _advertised_upstream_tips(db, upstream: str, timeout: float, *,
                              tenant_id: int, alias: str,
                              stack=None) -> dict[str, str]:
    """M-2: re-read the upstream's current ref advertisement (the ls-refs the
    prime helper already performs), using the bot credential ONLY on that
    upstream hop. No key/credential is ever logged or returned in an error.
    The value is compared with the cached prime's tip snapshot under the
    per-repo lock, so a first push that landed within the 5 s window cannot
    be counted as new by a second push."""
    import base64
    secret = get_bot_credential(db, tenant_id, alias, stack=stack)
    if secret is None:
        raise _git_quarantine.QuarantineError("upstream_fetch_failed")
    auth = "Basic " + base64.b64encode(
        f"mod-bot:{secret}".encode()).decode()
    url_up = upstream_base_url_fn(db, upstream)
    if url_up is None:
        raise _git_quarantine.QuarantineError("upstream_fetch_failed")
    http = get_upstream_sync_client(timeout=float(timeout))
    try:
        rpc_url = url_up.rstrip("/") + "/git-upload-pack"
        ls = http.post(rpc_url, content=_git_quarantine._build_ls_refs_request(),
                       headers=_git_quarantine._v2_headers(auth),
                       timeout=float(timeout))
    except httpx.HTTPError:
        raise _git_quarantine.QuarantineError("upstream_fetch_failed") from None
    finally:
        http.close()
    if ls.status_code != 200:
        raise _git_quarantine.QuarantineError("upstream_fetch_failed")
    return dict(_git_quarantine.parse_ls_refs(ls.content))


def _repo_lock_for(stack_id: int, alias: str) -> asyncio.Lock:
    k = _git_quarantine.gate_key(stack_id, alias)
    lock = _QUARANTINE_LOCKS.get(k)
    if lock is None:
        lock = asyncio.Lock()
        _QUARANTINE_LOCKS[k] = lock
    return lock


async def _hold_pack(body_iter, *, cap: int, initial: bytes = b"") -> tuple[bytes, object | None]:
    """Read the remaining stream into memory (<= 8 MiB) or a 0600 tempfile;
    over the cap fails closed with a QuarantineError("pack_too_large").

    `initial` carries the pack bytes that arrived in the SAME read as the
    command section (the router reads only up to the flush packet, so any
    bytes past it live in its buffer, not in the remaining stream)."""
    buf = bytearray(initial)
    n = len(initial)
    fh = None
    try:
        async for chunk in body_iter:
            n += len(chunk)
            if n > cap:
                raise _git_quarantine.QuarantineError("pack_too_large")
            if len(buf) + len(chunk) <= 8 * 1024 * 1024:
                buf += chunk
            else:
                if fh is None:
                    fh = tempfile.TemporaryFile(mode="w+b")
                    fh.write(bytes(buf))
                    buf.clear()
                fh.write(chunk)
        packed = bytes(buf) if fh is None else None
        if fh is not None:
            fh.seek(0)
            packed = fh.read()
        return packed, fh
    except Exception:
        if fh is not None:
            fh.close()
        raise


async def quarantine_gate(db, stack, repo_policy, parsed, prefix: bytes,
                          body_stream, *, initial_pack: bytes = b"",
                          setting_max: int,
                          mode: str, max_commits: int,
                          quarantine_timeout: int, gate_timeout: float,
                          max_repo_bytes: int, upstream: str,
                          secret: str | None = None, creds_source=None,
                          tenant_id: int, stack_id: int, alias: str,
                          op: str, jti: str | None = None,
                          path_scope: Optional[dict] = None):
    """The enforced path (called ONLY after gate_push passed and
    quarantine_mode == enforce). -> (verdict, pack_bytes) or raises
    QuarantineError. Fail closed: never forwards a byte on error.

    12-21.REPO-ACCESS-GRANTS (§4.3/§6): ``path_scope`` (built by
    path_scope_for from the ladder-resolved eff) carries the gate frame's
    OPTIONAL path_allow/path_deny keys — None keeps the frame byte-identical
    to today (mode off / unlinked / CE; an OLD gate 400s unknown keys)."""
    from starlette.concurrency import run_in_threadpool
    q = _git_quarantine
    if not q.needs_check(parsed.commands):
        return q.QuarantineVerdict(True, None, None, 0, []), None
    lock = _repo_lock_for(stack_id, alias)
    # a second push on the same repo waits at most _REPO_LOCK_WAIT_SECONDS,
    # then 429 (the module constant is the test seam).
    try:
        await asyncio.wait_for(lock.acquire(),
                               timeout=_REPO_LOCK_WAIT_SECONDS)
    except asyncio.TimeoutError:
        raise q.QuarantineError("repo_busy") from None
    try:
        held, fh = await _hold_pack(body_stream, cap=setting_max,
                                    initial=initial_pack)
        try:
            client = get_gate_client(db)
            key = q.gate_key(stack_id, alias)
            now = time.time()
            fresh = _PRIMED_AT.get(key)
            # M-2: the 5 s reuse window is only safe while the upstream's
            # advertised tips still match the tips the cached prime was built
            # from. A second push that landed after the first must RE-PRIME,
            # even inside the window. The ls-refs check is done under the
            # same per-key lock that covers prime + check.
            cached_tips = _PRIMED_TIPS.get(key)
            current_tips: dict[str, str] = {}
            if cached_tips is not None:
                current_tips = await run_in_threadpool(
                    _advertised_upstream_tips, db, upstream, gate_timeout,
                    tenant_id=tenant_id, alias=alias, stack=stack)
                if current_tips != cached_tips:
                    fresh = None
            if fresh is None or now - fresh >= 5.0:
                # The credential is ONLY on the upstream httpx hop, never on
                # the gate client and never in a log or a response. It is read
                # ONLY when priming actually happens (a fresh prime under 5 s
                # spends no vault read).
                import base64
                bot_secret = secret if secret is not None else get_bot_credential(
                    db, tenant_id, alias, stack=stack)
                if bot_secret is None:
                    raise q.QuarantineError("upstream_fetch_failed")
                auth = "Basic " + base64.b64encode(
                    f"mod-bot:{bot_secret}".encode()).decode()
                # the REPO BASE: prime_from_upstream appends the fixed
                # /info/refs and /git-upload-pack paths itself.
                url_up = upstream_base_url_fn(db, upstream)
                if url_up is None:
                    raise q.QuarantineError("upstream_fetch_failed")
                http = get_upstream_sync_client(timeout=float(gate_timeout))
                try:
                    # ssrf-ok: host validated against stacks.git.upstream_host by upstream_url(), never a request value
                    await run_in_threadpool(
                        q.prime_from_upstream, client, key,
                        http=http, url=url_up,
                        auth_header_value=auth,
                        max_repo_bytes=int(max_repo_bytes),
                        timeout=float(gate_timeout))
                    _PRIMED_AT[key] = time.time()
                    # snapshot the upstream tips that this prime saw. If the
                    # re-check above found none, take them now (one ls-refs
                    # inside prime_from_upstream), never a second full fetch.
                    _PRIMED_TIPS[key] = dict(current_tips or
                                            _advertised_upstream_tips(
                                                db, upstream, gate_timeout,
                                                tenant_id=tenant_id, alias=alias,
                                                stack=stack))
                finally:
                    http.close()
            facts = await run_in_threadpool(
                client.check, key, parsed.commands, held,
                max_pack_bytes=setting_max, max_commits=int(max_commits),
                timeout_seconds=int(quarantine_timeout),
                path_scope=path_scope)
            verdict = q.evaluate_verdict(
                facts, repo_policy, max_commits=int(max_commits),
                commands=parsed.commands)
            return verdict, held
        finally:
            if fh is not None:
                fh.close()
    finally:
        lock.release()


def get_upstream_sync_client(*, timeout: float):
    """The sync upstream client used for protocol-v2 priming. Tests
    monkeypatch THIS with a MockTransport client; never a real network."""
    return httpx.Client(follow_redirects=False, trust_env=False,
                        timeout=float(timeout))


def upstream_url_fn(db, upstream: str, suffix: str):
    """The existing validated upstream URL builder (kept as a separate name
    so monkeypatching the router-side helper does not break this seam)."""
    return upstream_url(db, upstream, suffix)

