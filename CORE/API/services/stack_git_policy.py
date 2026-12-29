"""GIT-BROKER-POLICY-1128 — per-stack git broker policy (default deny).

The policy half of the brokered-git-credentials design (option B2, owner Tim
11-28): a per-stack, tenant-admin-only policy object stored under the
`git_broker` key of the existing `persistent_stacks.caller_identity_config`
JSONB column (NO migration — a new key inside an existing column). Defaults
are DENY: a stack nobody configured has no git path at all.

Shape (C3, binding):
  {"enabled": false,
   "repos": [{"alias": "scarecrow", "upstream": "MOD-Private/<repo>",
              "read": true, "write": true,
              "branch_allow": ["agent/*"], "branch_deny": ["main", "release/*"],
              "allow_force": false, "allow_delete": false, "allow_tags": false,
              "max_push_bytes": null|int,
              "author_email_pattern": null|str,
              "merge": {"allowed": false, "into": "main", "require_checks": []}}],
   "updated_by_user_id": <server-set>, "updated_at": <server-set ISO>}

`author_email_pattern` and `merge` are STORED but INERT in slice 1 (slice 2
enforces authorship and merge). `allow_force=true` is refused outright: the
proxy cannot enforce force-push in slice 1, so configuring it would be a lie.

Everything here is pure read/validate — the routes that WRITE the policy live
in routers/persistent_stacks/identity_tenancy.py (the same tenant-admin pair
that owns caller-identity). No JSONB operators, no .astext, no flag_modified:
callers read-modify-write a NEW python dict.
"""
from __future__ import annotations

import fnmatch
import logging
import re
from typing import Optional

from pydantic import BaseModel, ConfigDict, StrictBool, field_validator, \
    model_validator

GIT_POLICY_KEY = "git_broker"

_ALIAS_RE = r"^[a-z][a-z0-9_]{0,31}$"
_UPSTREAM_RE = r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$"
_BRANCH_RE = r"^[A-Za-z0-9._/*-]{1,128}$"

logger = logging.getLogger(__name__)

_ZERO_SHA = "0" * 40  # the all-zeros "new" field of a delete command (brief 4)


def _check_alias(v: str) -> str:
    # FIX-GIT-BROKER-REVIEW-A2-1128 (L-3): fullmatch, not match — `$` accepts
    # a trailing newline, so "scarecrow\n" used to pass and the newline
    # spliced into the vault secret name git_broker_<alias>.
    if not re.fullmatch(_ALIAS_RE, v):
        raise ValueError(
            "alias must match ^[a-z][a-z0-9_]{0,31}$ (the vault secret name "
            "git_broker_<alias> must stay a valid secret name)")
    return v


def _check_upstream(v: str) -> str:
    # FIX-GIT-BROKER-REVIEW-A2-1128 (L-3): fullmatch (see _check_alias).
    if not re.fullmatch(_UPSTREAM_RE, v):
        raise ValueError("upstream must match owner/repo with [A-Za-z0-9._-] parts")
    if v.count("/") != 1:
        raise ValueError("upstream must carry exactly one slash")
    if ".." in v:
        raise ValueError("upstream must not contain '..'")
    if v.endswith(".git"):
        raise ValueError("upstream must not carry a .git suffix")
    return v


def _check_branch_pattern(v: str) -> str:
    # FIX-GIT-BROKER-REVIEW-A2-1128 (L-3): fullmatch (see _check_alias) — a
    # trailing newline in a branch pattern used to pass and then reached the
    # ref_allowed glob + the upstream refspec.
    if not re.fullmatch(_BRANCH_RE, v):
        raise ValueError("branch pattern must match ^[A-Za-z0-9._/*-]{1,128}$")
    if ".." in v or v.startswith("/") or "//" in v:
        raise ValueError(
            "branch pattern must not contain '..', start with '/' or contain '//'")
    if v in ("*", "**"):
        raise ValueError(
            "a bare '*' or '**' branch pattern is refused (it would allow every "
            "branch, including main)")
    return v


def _check_author_email_pattern(v: str) -> str:
    """F-3 (FIX-GIT-BROKER-PUSH-1129): ``author_email_pattern`` is matched with
    ``fnmatch.fnmatchcase`` (services/stack_git_quarantine.py ``_email_matches``)
    — a GLOB, not a regex. A regex such as
    ``^[A-Za-z0-9._+-]+@example\\.com$`` silently matches NOTHING, so every
    allowed push is refused ``author_mismatch``. A pattern that LOOKS like a
    regex is refused at the policy PUT with a clear message instead.

    Glob examples that DO work: ``*@example.com`` (any author on that
    domain), ``devuser@*`` (one author, any domain),
    ``*-dev@example.com`` (a name prefix). ``?`` (one char) and a BALANCED
    ``[...]`` set are the glob forms that are accepted."""
    if not isinstance(v, str) or not v:
        raise ValueError("author_email_pattern must be a non-empty string")
    if len(v) > 128:
        raise ValueError("author_email_pattern must be at most 128 characters")
    regex_only = set("^$\\()|+{}")
    hit = sorted({ch for ch in v if ch in regex_only})
    if hit:
        raise ValueError(
            "author_email_pattern is a glob such as *@example.com, not a "
            "regex (it is matched with fnmatch): "
            + " ".join(repr(ch) for ch in hit)
            + " are refused so a regex cannot silently refuse every push")
    # balanced brackets only: "[a-z" is a broken regex/glob, refuse it.
    depth = 0
    for ch in v:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth < 0:
                raise ValueError(
                    "author_email_pattern brackets are unbalanced (a glob set "
                    "looks like [a-z])")
    if depth:
        raise ValueError(
            "author_email_pattern brackets are unbalanced (a glob set "
            "looks like [a-z])")
    return v


class GitMerge(BaseModel):
    """The merge step (slice 2). Stored INERT in slice 1; strict anyway so a
    tenant admin cannot save a shape slice 2 would misread."""
    model_config = ConfigDict(extra="forbid")
    allowed: StrictBool = False
    into: str = "main"
    require_checks: list[str] = []

    @field_validator("into")
    def _into_ok(v: str) -> str:
        return _check_branch_pattern(v)


class GitRepoPolicy(BaseModel):
    """One brokered repo. `allow_force=true` is a 422 in this release: the
    proxy cannot enforce it (Gitea branch protection does), so configuring it
    would be a lie."""
    model_config = ConfigDict(extra="forbid")
    alias: str
    upstream: str
    read: StrictBool = False
    write: StrictBool = False
    branch_allow: list[str] = []
    branch_deny: list[str] = []
    allow_force: StrictBool = False
    allow_delete: StrictBool = False
    allow_tags: StrictBool = False
    max_push_bytes: Optional[int] = None
    author_email_pattern: Optional[str] = None
    merge: GitMerge = GitMerge()
    # GIT-BROKER-QUARANTINE-1128 (C11): merge commits are refused by default
    # (a push carrying a commit with >=2 parents is ref_denied
    # merge_commit_not_allowed) unless a tenant admin opts in per repo.
    allow_merge_commits: StrictBool = False
    # 12-21.REPO-ACCESS-GRANTS (design §1.3): the Code-Repos registry row this
    # entry is LINKED to, or None for a hand-set entry ("unlinked"). Set by the
    # grants bridge (the grants service's ensure_linked_entry) or by an
    # admin PUT; validated against the tenant's LIVE registry rows at every
    # policy write (validate_repo_links below) — a link to a missing/foreign/
    # deleted repo refuses the write (invalid_repo_link). Stored as an INT
    # here; the FK is enforced at write time, not by the JSONB.
    repo_id: Optional[int] = None

    @field_validator("alias")
    def _alias_ok(v: str) -> str:
        return _check_alias(v)

    @field_validator("upstream")
    def _upstream_ok(v: str) -> str:
        return _check_upstream(v)

    @field_validator("branch_allow", "branch_deny")
    def _branch_patterns_ok(v: list[str]) -> list[str]:
        for p in v:
            _check_branch_pattern(p)
        return v

    @field_validator("allow_force")
    def _force_refused(v: bool) -> bool:
        if v:
            raise ValueError(
                "allow_force=true is not available in this release: the proxy "
                "cannot enforce force-push, so it cannot be allowed")
        return v

    @field_validator("max_push_bytes")
    def _size_ok(v: Optional[int]) -> Optional[int]:
        if v is not None and v <= 0:
            raise ValueError("max_push_bytes must be a positive byte count")
        return v

    @field_validator("author_email_pattern")
    def _author_glob_ok(v: Optional[str]) -> Optional[str]:
        if v is not None:
            return _check_author_email_pattern(v)
        return v

    @field_validator("repo_id")
    def _repo_id_shape_ok(v: Optional[int]) -> Optional[int]:
        # SHAPE only (positive int or None) — the live/same-tenant check needs
        # the DB and runs at every policy WRITE (validate_repo_links). The
        # stored-blob read path (policy_for_stack) must never fail on a link
        # whose repo was deleted afterwards: that reads back as linked, and
        # the enforcement points fail closed (grant_denied/repo_not_live).
        if v is not None and (not isinstance(v, int) or isinstance(v, bool)
                              or v <= 0):
            raise ValueError("repo_id must be a positive integer or null")
        return v


def _policy_invariants(p) -> None:
    """Cross-field rules shared by GitPolicy (the stored shape) and GitPolicyIn
    (the PUT body, in identity_tenancy.py): enabled needs at least one repo,
    every repo needs a non-empty branch_allow when enabled, aliases unique."""
    if p.enabled:
        if not p.repos:
            raise ValueError("enabled=true requires at least one repo entry")
        for r in p.repos:
            if not r.branch_allow:
                raise ValueError("branch_allow must be non-empty when enabled")
    aliases = [r.alias for r in p.repos]
    if len(aliases) != len(set(aliases)):
        raise ValueError("duplicate alias in repos")


class GitPolicy(BaseModel):
    """The whole stored policy (the `git_broker` value inside
    caller_identity_config). `updated_by_user_id`/`updated_at` are SERVER-set
    bookkeeping — the PUT body model (GitPolicyIn, in identity_tenancy.py)
    does not even accept them, so a client-sent value 422s."""
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool = False
    repos: list[GitRepoPolicy] = []
    updated_by_user_id: Optional[int] = None
    updated_at: Optional[str] = None

    @model_validator(mode="after")
    def _invariants(self):
        _policy_invariants(self)
        return self


def _default_policy() -> GitPolicy:
    """The all-disabled constant (default deny)."""
    return GitPolicy()


def policy_for_stack(stack) -> GitPolicy:
    """Read a stack's stored policy. DEFAULT DENY: a NULL column, a non-dict,
    a missing `git_broker` key or ANY validation failure of the stored value
    returns an all-disabled GitPolicy and logs a warning WITHOUT the value
    (a corrupt stored blob must never reach the proxy logic, and must never
    be echoed into a log)."""
    cfg = getattr(stack, "caller_identity_config", None)
    if not isinstance(cfg, dict):
        return _default_policy()
    stored = cfg.get(GIT_POLICY_KEY)
    if not isinstance(stored, dict):
        return _default_policy()
    try:
        return GitPolicy.model_validate(stored)
    except Exception:  # noqa: BLE001 - any invalid blob reads as disabled
        logger.warning(
            "git broker policy stored value failed validation; reading as "
            "disabled (stack=%s)", getattr(stack, "id", "?"))
        return _default_policy()


def repo_policy(stack, alias: str) -> Optional[GitRepoPolicy]:
    """The repo entry for `alias`, or None. None UNLESS the policy is enabled
    and the alias is present — a disabled policy hides every repo."""
    policy = policy_for_stack(stack)
    if not policy.enabled:
        return None
    for r in policy.repos:
        if r.alias == alias:
            return r
    return None


def ref_allowed(repo: GitRepoPolicy, refname: str) -> tuple[bool, str]:
    """C3 glob rule: pattern matched with fnmatch.fnmatchcase against the
    branch name (refs/heads/ stripped; '*' also matches '/'); branch_deny
    beats branch_allow; refs outside refs/heads/ are denied unless allow_tags
    and under refs/tags/. Reasons are the C7 `ref_denied` set (delete is
    brief 4's job — not decided here)."""
    if refname.startswith("refs/heads/"):
        branch = refname[len("refs/heads/"):]
        for p in repo.branch_deny:
            if fnmatch.fnmatchcase(branch, p):
                return (False, "branch_denied")
        for p in repo.branch_allow:
            if fnmatch.fnmatchcase(branch, p):
                return (True, "")
        return (False, "branch_not_allowed")
    if refname.startswith("refs/tags/"):
        if repo.allow_tags:
            return (True, "")
        return (False, "tag_not_allowed")
    return (False, "non_branch_ref")


def validate_repo_links(db, stack, repos) -> None:
    """12-21.REPO-ACCESS-GRANTS (design §1.3): every entry's OPTIONAL repo_id
    must reference a LIVE registry row in the SAME tenant as the stack, else
    the policy write is refused (ValueError -> the router maps it to 422
    invalid_repo_link). Unlinked entries (repo_id None) pass untouched.
    Called at every policy WRITE (the tenant-admin PUT and the grants bridge);
    the read path never calls it (a deleted repo reads back linked and the
    enforcement points fail closed).

    CE-safe: models.GitRepo is PAID-ONLY (the repo registry), so in a CE
    build there IS no registry and ANY repo_id is refused (fail closed) —
    the field exists on the policy shape but can never point at a link."""
    import models  # local import: services must not depend on routers/models
                   # at import time in this module's load order
    repo_model = getattr(models, "GitRepo", None)
    for r in repos or []:
        rid = getattr(r, "repo_id", None)
        if rid is None:
            continue
        if repo_model is None:
            raise ValueError(
                f"invalid_repo_link: repo_id {rid} cannot be linked in this "
                f"edition (the git-repos registry is not present)")
        row = (db.query(repo_model)
               .filter(repo_model.id == int(rid),
                       repo_model.tenant_id == stack.tenant_id,
                       repo_model.deleted_at.is_(None)).first())
        if row is None:
            raise ValueError(
                f"invalid_repo_link: repo_id {rid} is not a live git repo of "
                f"this tenant")
