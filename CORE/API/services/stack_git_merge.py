"""GIT-BROKER-MERGE-1128 — the MOD merge endpoint (owner Tim 11-28 Q3 A:
MOD creates and merges a pull request through the Gitea API with the vault
bot credential; Q2 B: the broker's FIRST USE stays held until the quarantine
AND the merge are green).

    POST /v1/stacks/{stack_id}/git/{alias}/merge   (routers/stack_git.py)

Everything policy/evidence/Gitea lives HERE so the router stays thin and the
policy is unit-testable without HTTP. NO git runs here (C12: git lives in the
git-gate sidecar); this brief talks only to the Gitea HTTP API, and in tests
that API is ALWAYS an httpx.MockTransport (never a real git server, never the
real hub).

Evidence (C11): the author check the merge requires is the stack_git_op audit
row QUARANTINE-WIRE writes — details["quarantine"] = {checked, mode, commits,
author_ok, tips:[{ref,new_sha}]} with the row's top-level result "ok". The
merge reads the newest <=200 such rows within 7 days (SQL filters event_name/
tenant/timestamp ONLY, then matches details in Python — NEVER a JSONB
operator, never .astext) and demands one whose tips carry refs/heads/<source>
at the CURRENT head sha Gitea just reported. A commit pushed while quarantine_
mode was off, or pushed after the check by someone else, can never be merged
(the sha would not match).

Gitea shapes are from the hub's OWN swagger (1.23.5, swagger.v1.json, read
without credentials): GET /repos/{owner}/{repo}/branches/{branch} ->
{commit:{id}}; POST /repos/{owner}/{repo}/pulls body {head,base,title,body};
GET /repos/{owner}/{repo}/pulls/{base}/{head}; POST /repos/{owner}/{repo}/pulls/{index}/merge
body {Do, head_commit_id, delete_branch_after_merge, force_merge} (Do is the
ONLY required field; the enum offers merge|rebase|rebase-merge|squash|
fast-forward-only|manually-merged — this endpoint always sends "merge" and
NEVER force_merge, which would bypass branch protection). The status CODES
below are UNVERIFIED against a live server (the swagger lists which ones exist
per call; the meanings come from the brief) — PROOF on the real hub proves
them.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

import httpx
import models
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, field_validator

from services import platform_settings as _platform_settings
from services import stack_git_policy as _git_policy
from services import stack_git_broker as _git_broker

logger = logging.getLogger(__name__)

MERGE_EVENT = "stack_git_merge"          # C11 audit event
QUARANTINE_CHECK = "quarantine"          # the ONLY check name this release knows
GIT_MERGE_MAX_EVIDENCE_ROWS = 200        # newest rows read (C11)
GIT_MERGE_EVIDENCE_DAYS = 7              # evidence window (C11)
GIT_MERGE_RATE_DEFAULT = 6               # stacks.git.merge_per_min_per_stack
GIT_MERGE_CONNECT_TIMEOUT = 10.0
GIT_MERGE_READ_TIMEOUT = 30.0
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

# branch NAME (no glob): the policy branch pattern minus "*", max 128.
_BRANCH_NAME_RE = r"^[A-Za-z0-9._/-]{1,128}$"


def _check_branch_name(v: str) -> str:
    if not re.fullmatch(_BRANCH_NAME_RE, v):
        raise ValueError("branch name must match ^[A-Za-z0-9._/-]{1,128}$")
    if "*" in v or ".." in v or v.startswith("/") or "//" in v:
        raise ValueError("a merge branch name is a name, not a glob")
    return v


class MergeRequestBody(BaseModel):
    """POST body: {"source": "<branch>", "into": "<branch>"}. extra="forbid";
    ``into`` defaults to "main" (the usual policy target) when omitted."""
    model_config = ConfigDict(extra="forbid")
    source: str
    into: str = "main"

    @field_validator("source", "into")
    def _branch_ok(v: str) -> str:
        return _check_branch_name(v)


def _merge_rate_ok(db, stack_id: int) -> bool:
    """In-process per-minute bucket keyed ("merge", stack) — the circuit
    breaker stacks.git.merge_per_min_per_stack (C11). Same shape as
    stack_git_broker._git_rate_ok, its own bucket key so a merge never
    spends a proxy-op budget (and vice versa)."""
    try:
        per_stack = int(_platform_settings.get_setting(
            "stacks.git.merge_per_min_per_stack", db=db))
    except Exception:  # noqa: BLE001 — settings failure = the default bucket
        per_stack = GIT_MERGE_RATE_DEFAULT
    if per_stack <= 0:
        per_stack = GIT_MERGE_RATE_DEFAULT
    now = time.monotonic()
    with _git_broker._GIT_BUCKET_LOCK:
        dq = _git_broker._GIT_BUCKET.setdefault(("merge", int(stack_id)), [])
        while dq and now - dq[0] > 60.0:
            dq.pop(0)
        if len(dq) >= per_stack:
            return False
        dq.append(now)
    return True


def _quarantine_mode(db) -> str:
    try:
        v = _platform_settings.get_setting("stacks.git.quarantine_mode", db=db)
    except Exception:  # noqa: BLE001 — fail closed: enforce is the default
        return "enforce"
    return v if v in ("off", "enforce") else "enforce"


def evidence_ok(db, stack, alias: str, source: str, head_sha: str) -> bool:
    """C11 evidence: ONE stack_git_op audit row, result "ok", for THIS stack
    + alias, whose details.quarantine says checked + author_ok and whose tips
    carry refs/heads/<source> at the CURRENT head sha. SQL filters event/
    tenant/timestamp ONLY (never a JSONB operator, never .astext); the
    details are matched in Python over AT MOST the 200 newest rows within 7
    days."""
    if not _SHA_RE.fullmatch(head_sha or ""):
        return False
    since = datetime.now(timezone.utc) - timedelta(days=GIT_MERGE_EVIDENCE_DAYS)
    try:
        # r5-lock-ok: merge evidence read owned by this service
        rows = (db.query(models.AuditEvent)
                .filter(models.AuditEvent.event_name == "stack_git_op",
                        models.AuditEvent.tenant_id == stack.tenant_id,
                        models.AuditEvent.timestamp >= since)
                .order_by(models.AuditEvent.timestamp.desc())
                .limit(GIT_MERGE_MAX_EVIDENCE_ROWS).all())
    except Exception:  # noqa: BLE001 — an audit-read failure fails closed
        logger.warning("merge evidence read failed (stack=%s)", stack.id)
        return False
    want_ref = f"refs/heads/{source}"
    for ev in rows:
        d = getattr(ev, "details", None)
        if not isinstance(d, dict):
            continue
        # F-2 (FIX-GIT-BROKER-PUSH-1129): the push route writes this row with
        # result "allowed" BEFORE it forwards anything (_audit_git_open) and
        # updates the SAME row to "ok" best-effort AFTER the stream ends
        # (_audit_git_close). The live proof (PROOF-CPU4-BROKER-PASS5-1129 F-2)
        # read the push row as result "allowed" with the quarantine evidence
        # on it - a missed/late close update left "allowed" - and the lookup
        # demanded "ok", so a POSITIVE merge never succeeded. "allowed" IS
        # evidence: the row only exists once the refname policy AND the
        # quarantine author check passed, and the sha binding below is still
        # against the CURRENT head Gitea just reported. "denied" rows (the
        # refusal rows) and every other result stay refused.
        if d.get("result") not in ("ok", "allowed"):
            continue
        if d.get("stack_id") != stack.id or d.get("alias") != alias:
            continue
        q = d.get("quarantine")
        if not isinstance(q, dict) or q.get("checked") is not True:
            continue
        if q.get("author_ok") is not True:
            continue
        for tip in (q.get("tips") or []):
            if (isinstance(tip, dict) and tip.get("ref") == want_ref
                    and tip.get("new_sha") == head_sha):
                return True
    return False


def decide_merge(db, stack, repo, body, settings=None):
    """The PURE policy + evidence decision (no network): ->
    (ok, code, reason, details). ``repo`` is repo_policy() (None = policy
    disabled / alias unknown). ``settings`` lets a caller (or a test) inject
    {"quarantine_mode": ...}; read from the registry when None. check_unknown
    is evaluated BEFORE any Gitea call (C11)."""
    mode = (settings or {}).get("quarantine_mode") or _quarantine_mode(db)
    details = {"stack_id": stack.id, "alias": None, "repo": None,
               "source": body.source, "into": body.into,
               "pr_number": None, "head_sha": None,
               "result": "denied", "deny_reason": None}
    if repo is None:
        enabled = _git_policy.policy_for_stack(stack).enabled
        reason = "alias_unknown" if enabled else "policy_disabled"
        details["deny_reason"] = reason
        return (False, "merge_not_allowed", reason, details)
    details["alias"] = repo.alias
    details["repo"] = repo.upstream
    if not repo.merge.allowed:
        details["deny_reason"] = "merge_disabled"
        return (False, "merge_not_allowed", "merge_disabled", details)
    # the SOURCE branch must be an allowed push ref (C11: ref_denied reasons
    # are the policy's; a source nobody may push to can never be merged).
    ok_ref, ref_reason = _git_policy.ref_allowed(
        repo, f"refs/heads/{body.source}")
    if not ok_ref:
        details["deny_reason"] = "source_not_allowed"
        return (False, "merge_not_allowed", "source_not_allowed",
                {**details, "source_reason": ref_reason})
    if body.into != repo.merge.into:
        details["deny_reason"] = "target_not_allowed"
        return (False, "merge_not_allowed", "target_not_allowed", details)
    for chk in repo.merge.require_checks:
        if chk != QUARANTINE_CHECK:
            details["deny_reason"] = "check_unknown"
            return (False, "merge_not_allowed", "check_unknown", details)
    # Q2 B hold: even WITHOUT "quarantine" in require_checks the endpoint
    # refuses unless the quarantine circuit breaker is armed (enforce), so a
    # merge can never ride a path whose pushes are unchecked.
    if mode != "enforce":
        details["deny_reason"] = "evidence_missing"
        return (False, "merge_not_allowed", "evidence_missing", details)
    return (True, "", None, details)

# ---------------------------------------------------------------------------
# The Gitea half. EVERY upstream HTTP here is the Gitea API over https built
# ONLY from stacks.git.upstream_host + the policy upstream (never request
# input); in tests the transport is ALWAYS an httpx.MockTransport.
# ---------------------------------------------------------------------------


def _gitea_client():
    """The async client factory (tests monkeypatch THIS with a MockTransport
    client: no real git server, no network). follow_redirects False, trust_env
    False, connect 10 s / read 30 s (the CONTRACT's 10/30)."""
    return httpx.AsyncClient(
        follow_redirects=False, trust_env=False,
        timeout=httpx.Timeout(GIT_MERGE_READ_TIMEOUT,
                              connect=GIT_MERGE_CONNECT_TIMEOUT))


class GiteaClient:
    """The four calls of the merge flow on https://<host>/api/v1 with HTTP
    Basic mod-bot:<vault secret> (Gitea accepts a PAT as the Basic password).
    owner/repo come from the POLICY upstream, never from the body. The
    secret is held only in this object's auth tuple: never logged, never in a
    response, never in an audit row."""

    def __init__(self, api_base: str, upstream: str, secret: str):
        import base64
        self._base = api_base
        self._repo = "/".join(quote(part, safe="")
                              for part in upstream.split("/"))
        # The Basic header is built HERE (same pattern as the proxy routes of
        # brief 3): httpx's per-request `auth=` tuple is applied AFTER the
        # transport sees the request, so a MockTransport handler would never
        # see it. The secret lives only in this header string.
        self._auth = {"Authorization": "Basic " + base64.b64encode(
            f"mod-bot:{secret}".encode()).decode()}

    async def branch_head(self, branch: str):
        """GET /repos/{owner}/{repo}/branches/{branch} -> (200, sha) or
        (404, None); any other status -> (status, None)."""
        async with _gitea_client() as c:
            r = await c.get(  # ssrf-ok: host from platform setting stacks.git.upstream_host, never a request value
                            f"{self._base}/branches/{quote(branch, safe='')}",
                            headers=self._auth)
        if r.status_code == 200:
            body = r.json() if "json" in r.headers.get(
                "content-type", "") else {}
            commit = (body or {}).get("commit") or {}
            return (200, commit.get("id"))
        return (r.status_code, None)

    async def find_pr(self, base: str, head_branch: str):
        """GET /repos/{owner}/{repo}/pulls/{base}/{head} (swagger repoGetPull
        RequestByBaseHead) -> (200, number) or (404, None) / (status, None).
        ``head`` is a BRANCH ref (branch name or owner:branch), NEVER a commit
        sha: a sha lookup 404s and would create a duplicate PR on every
        request (REVIEW-GIT-BROKER-ROUND2-1128 M-7)."""
        async with _gitea_client() as c:
            r = await c.get(  # ssrf-ok: host from platform setting stacks.git.upstream_host, never a request value
                f"{self._base}/pulls/{quote(base, safe='')}"
                f"/{quote(head_branch, safe='')}", headers=self._auth)
        if r.status_code == 200:
            return (200, (r.json() or {}).get("number"))
        return (r.status_code, None)

    async def create_pr(self, base: str, head: str, title: str, body: str):
        """POST /repos/{owner}/{repo}/pulls {head, base, title, body} ->
        (201, number) or (status, None). A repeat create answers 409 (PR
        exists) / 422 (no commits between head and base)."""
        async with _gitea_client() as c:
            r = await c.post(  # ssrf-ok: host from platform setting stacks.git.upstream_host, never a request value
                             f"{self._base}/pulls", headers=self._auth,
                             json={"head": head, "base": base,
                                   "title": title, "body": body})
        if r.status_code == 201:
            return (201, (r.json() or {}).get("number"))
        return (r.status_code, None)

    async def merge_pr(self, index: int, head_sha: str):
        """POST /repos/{owner}/{repo}/pulls/{index}/merge with Do "merge"
        (a merge commit — the Gitea branch-protection default), head_commit_id
        = the sha read in step 1, delete_branch_after_merge False and force_
        merge ALWAYS False (force_merge would bypass branch protection; the
        constant False is asserted in a test). -> (status, None)."""
        async with _gitea_client() as c:
            r = await c.post(  # ssrf-ok: host from platform setting stacks.git.upstream_host, never a request value
                             f"{self._base}/pulls/{int(index)}/merge",
                             headers=self._auth,
                             json={"Do": "merge",
                                   "head_commit_id": head_sha,
                                   "delete_branch_after_merge": False,
                                   "force_merge": False})
        return (r.status_code, None)


def _api_base(db, upstream: str):
    """https://<stacks.git.upstream_host>/api/v1/repos/<owner>/<repo> — built
    ONLY from the validated host setting + the policy upstream (the same
    validation as _git_broker._git_upstream_base, which guards it), never from
    request input. -> str or None (not configured)."""
    base = _git_broker._git_upstream_base(db, upstream)
    if base is None:
        return None
    scheme, _, rest = base.partition("://")
    host, _, _repo = rest.partition("/")
    return f"{scheme}://{host}/api/v1/repos/{upstream}"


async def run_merge(db, stack, repo, body, *, settings=None,
              client: Optional[GiteaClient] = None):
    """The orchestration: decide -> branch head (step 1) -> evidence -> find-
    or-create PR -> merge. -> (status, code, reason, payload) with payload
    the 200 body {result:"merged", pr_number, head_sha} on success or None.
    NO upstream call happens unless decide passed; the secret is fetched by
    the ROUTER (fail-closed audit first) and only then does a GiteaClient
    exist."""
    ok, code, reason, details = decide_merge(db, stack, repo, body, settings)
    if not ok:
        return (403, code, reason, None)
    if client is None:
        # the router maps a missing vault secret to 503 git_broker_not_configured
        return (503, "git_broker_not_configured", None, None)
    try:
        return await _run_merge_net(db, stack, repo, body, client)
    except httpx.HTTPError:  # timeouts/connect errors: fail closed, no leak
        return (502, "upstream_git_unavailable", None, None)


async def _run_merge_net(db, stack, repo, body, client):
    status, head_sha = await client.branch_head(body.source)
    if status == 404:
        return (404, "branch_not_found", None, None)
    if status != 200 or not head_sha:
        return (502, "upstream_git_unavailable", None, None)
    # M-6 (REVIEW-GIT-BROKER-ROUND2-1128): the evidence row is bound to THIS
    # stack + alias + the CURRENT head sha, but NOT to the requesting PRINCIPAL:
    # a stack_git_op row stores ids/classes only (jti of the git token, remote_
    # ip_class, ip_prefix) and the merge request carries a stack IDENTITY token
    # (claims stack_id/tenant_id/app_id) — no shared principal id exists in
    # either, so requester-vs-pusher cannot be compared without a new stored
    # field (out of this brief's EDITS: no models.py, no migration). Reported
    # NOT-FIXED with that exact reason; the row's own author_ok + sha match is
    # the strongest binding available.
    if not evidence_ok(db, stack, repo.alias, body.source, head_sha):
        return (403, "merge_not_allowed", "evidence_missing", None)
    pr_number = None
    # M-7: the lookup is keyed on the head BRANCH, so a repeat merge request
    # for the same pair REUSES the open PR (idempotent, no duplicate race).
    status, pr_number = await client.find_pr(body.into, body.source)
    if status == 404:
        title = f"MOD agent merge: {body.source} into {body.into}"
        pr_body = f"MOD stack {stack.id}: {body.source} @ {head_sha}"
        status, pr_number = await client.create_pr(body.into, head_sha,
                                                   title, pr_body)
        if status == 422:
            # no commits between head and base: nothing to merge
            return (409, "merge_conflict", "nothing_to_merge", None)
        if status == 409:
            status2, pr_number = await client.find_pr(body.into, body.source)
            if status2 != 200 or pr_number is None:
                return (502, "upstream_git_unavailable", None, None)
    elif status != 200:
        return (502, "upstream_git_unavailable", None, None)
    if pr_number is None:
        return (502, "upstream_git_unavailable", None, None)
    status, _ = await client.merge_pr(int(pr_number), head_sha)
    if status == 200:
        return (200, "", None, {"result": "merged", "pr_number": pr_number,
                                "head_sha": head_sha})
    # F-12 (FIX-BROKER-SMALL-1130): a merge that 404/409/502s AFTER a PR was
    # found-or-created still carries that pr_number + head_sha in the payload,
    # so the ROUTER's audit update records the FINAL outcome (result + pr_number)
    # on the SAME row instead of leaving result=allowed / pr_number=None.
    outcome = {"pr_number": pr_number, "head_sha": head_sha}
    if status in (405, 423):
        return (409, "merge_conflict", "not_mergeable", outcome)
    if status == 409:
        return (409, "merge_head_changed", None, outcome)
    if status == 404:
        return (404, "branch_not_found", None, outcome)
    return (502, "upstream_git_unavailable", None, outcome)
