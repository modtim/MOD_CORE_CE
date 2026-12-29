"""GX.A3 — app-key scope enforcement (default deny) + stack-pinned key (formerly deploy token).

An API key with ``app_id`` set is an **app key**. Every authenticated
request carrying one is checked HERE, in one central place (the auth
dependencies call :func:`check_app_scope`), against:

  1. the app row — must exist, not be soft-deleted, status ``active``;
  2. the route — ``(method, path)`` must match one of the allowlist
     templates below; unmatched routes are denied (a new route can never
     silently accept an app key);
  3. the resource — the path's workflow/run/version/cog id must be inside
     the app's ``allowed_workflow_ids`` / ``allowed_folder_ids`` (cogs by
     descendant walk, depth-bounded).

Denials raise ``HTTPException(403, detail="app_key_scope_denied")`` and
log an ``AUTH_APP_SCOPE_DENIED`` audit event, rate-limited to one per
key+route per minute (in-process) so a stuck polling client cannot flood
the audit table.

Non-app keys (``app_id IS NULL``) and Bearer-only requests bypass this
entirely (``check_app_scope`` no-ops).
"""
from __future__ import annotations

import logging
import re
import time
from typing import Iterable, NamedTuple, Optional

from fastapi import HTTPException

logger = logging.getLogger(__name__)

# resource_kind values:
#   none       — no resource check (tenant/app-owned surface)
#   workflow   — {workflow_id} must be in allowed_workflow_ids
#   version    — {version_id} -> WorkflowVersion.workflow_id in scope
#   run        — {run_id} -> WorkflowRun.workflow_id in scope (one query)
#   cog        — {cog_id} in allowed_folder_ids or a descendant thereof
#   own-app    — {app_id} path param must equal the key's app_id
#   app-stack  — {stack_id} must be the App's own target stack (same tenant,
#                not torn down) and {service} its target stack_service; OR
#                (12-06.APP-STACKCALL-VIA-GRANT) ANOTHER same-tenant stack that
#                has a call grant naming this App (caller_kind=app) whose
#                allowed_rules (if any) cover this service/method/path. The
#                grant is required in BOTH modes: ``stacks.call_grants_enforce``
#                = observe never widens an App's scope, it only governs the
#                later grant check for callers that scope already admitted.
#
# Template extensions (compiled by _compile_rule): ``{name:seg}`` = exactly
# one non-empty path segment (no ``/``); a TRAILING ``/{name:opt}`` = the
# rest of the path, optional (matches with or without ``/<tail>``).
# Generic stack call route (routers/stack_call.py, router prefix /stacks,
# mounted under /v1 in main.py): all five methods the router serves.
STACK_CALL_RULES: tuple = tuple(
    (m, "/v1/stacks/{stack_id}/services/{service:seg}/call/{path:opt}", "app-stack")
    for m in ("GET", "POST", "PUT", "PATCH", "DELETE")
)

APP_SCOPE_ALLOWLIST: tuple = (
    ("GET", "/v1/road/{workflow_id}", "workflow"),
    ("GET", "/v1/road/{workflow_id}/runs", "workflow"),
    ("POST", "/v1/road/workflow-versions/{version_id}/run", "version"),
    # BUILD-APPKEY-RUN-ENDPOINTS-1130 [V:1.1.2] — an App SEEING a version of an
    # allowed workflow (owner decision 11-30: workflow 9 version 8 must be
    # visible AND startable when workflow 9 is in the list). Same `version` kind
    # as the run row above: the version's workflow must be inside
    # allowed_workflow_ids, else 403 app_key_scope_denied (unchanged machinery).
    ("GET", "/v1/road/workflow-versions/{version_id}", "version"),
    ("GET", "/v1/road/workflow-runs/{run_id}", "run"),
    ("GET", "/v1/road/workflow-runs/{run_id}/progress", "run"),
    ("GET", "/v1/road/workflow-runs/{run_id}/node-status", "run"),
    # BUILD-APPKEY-RUN-ENDPOINTS-1130 [V:1.1.2] — the other run panels an App
    # waits for. Same `run` kind as the three rows above: the FUNNEL verdict
    # stays the App's allowed_workflow_ids (403 app_key_scope_denied outside
    # scope, unchanged), and the per-key "this key started the run" check lives
    # in the handlers (404, never 403 - existence must not leak).
    ("GET", "/v1/road/workflow-runs/{run_id}/detailed-log", "run"),
    ("GET", "/v1/road/workflow-runs/{run_id}/status", "run"),
    ("POST", "/v1/road/workflow-runs/{run_id}/cancel", "run"),
    ("GET", "/v1/runs/{run_id}", "run"),
    ("GET", "/v1/runs/{run_id}/result", "run"),
    ("GET", "/v1/runs/{run_id}/previews", "run"),
    ("POST", "/v1/runs/ephemeral-inputs", "none"),
    ("GET", "/v1/assets/{cog_id}", "cog"),
    ("GET", "/v1/assets/{cog_id}/download", "cog"),
    # BUILD-APPKEY-RUN-ENDPOINTS-1130 [V:1.1.2] — an App reading the BYTES of
    # its own run outputs. `none` kind: the funnel only admits the ROUTE (the
    # blob/cog resource is not an App-list id), and the handler requires the
    # blob/cog to belong to an output of a run THIS key started (404 otherwise,
    # same no-existence-leak posture as the tenant-scoped lookup above).
    ("GET", "/v1/files/content-by-hash/{content_hash:seg}", "none"),
    ("GET", "/v1/assets/{cog_id}/preview-url", "cog"),
    ("GET", "/v1/assets/{cog_id}/stream", "cog"),
    ("GET", "/v1/assets/{cog_id}/thumbnail", "cog"),
    # BUILD-DOROTHY1-BULK-ACCESS-CHECK-113 [V:1.1.3] - bulk "which ids may this
    # end user read" (handler requires the verified X-Mod-Assertion).
    ("POST", "/v1/apps/files/access-check", "none"),
    # BUILD-DOROTHY-PULL-PATH-AND-PAYLOAD-DOC-113 [V:1.1.3] — the PULL half:
    # the listing has no id in its path, so its folder pin lives in the handler
    # (it walks the App's own allowed_folder_ids downward, never outside them);
    # the content route carries a cog id, so the funnel's own `cog` kind pins
    # it (allowed folder or descendant, depth-bounded) and the handler re-checks
    # that pin from the row. Both are reads only; both require the end user's
    # signed X-Mod-Assertion in addition to the app key.
    ("GET", "/v1/apps/files/list", "none"),
    ("GET", "/v1/apps/files/{cog_id}/content", "cog"),
    # DOROTHY-4 113 [V:1.1.3] - one-call app bundle installer. own-app: the
    # path {app_id} must be the key's own App (handler re-checks + hijack guard).
    ("POST", "/v1/apps/{app_id}/install-bundle", "own-app"),
    # BUILD-DOROTHY2-EFFECTIVE-ACCESS-113 [V:1.1.3] - the FLATTENED effective-access
    # view (reverse: who can read this file/folder; forward: the end user's readable
    # files, paged). `none` kind like the row above: the funnel only admits the
    # ROUTE; the handler requires the verified X-Mod-Assertion and answers only
    # inside the App's tenant (unknown for anything else, so nothing leaks).
    ("POST", "/v1/apps/files/effective-access", "none"),
    # BUILD-DIRECTORY-API-113 [V:1.1.3] - tenant-pinned user directory (lookup by
    # sub/email, group names). `none` kind: handler answers only inside the
    # App's own tenant; another tenant's user is the same 404 as an unknown one.
    ("GET", "/v1/apps/directory/users/lookup", "none"),
    ("GET", "/v1/apps/directory/users/{sub:seg}/groups", "none"),
    ("POST", "/v1/email/send", "none"),
    ("GET", "/v1/email/messages", "none"),
    ("GET", "/v1/email/messages/{message_id}", "none"),
    ("POST", "/v1/llm/chat/completions", "none"),
    ("POST", "/v1/llm/embeddings", "none"),  # BUILD-STACKCALL-MODEL-AUTH-AND-EMBEDDINGS-113
    ("POST", "/v1/llm/rerank", "none"),  # LLM-RERANK-ROUTE
    ("GET", "/v1/llm/models", "none"),
    # BUILD-CALLABLE-STACKS-ENDPOINT-113 [V:1.1.3] - the app lists the stacks it may call
    # (own account only; the handler pins the account and matches the app grant).
    ("GET", "/v1/me/callable-stacks", "none"),
    ("GET", "/v1/billing/credit-rate", "none"),  # 30.6.10 — tenant-wide public pricing read
    # 30.6.9 c9-J3 — PUT|GET /v1/road/by-slug/{slug}. Kind is `none`, NOT
    # the design's `own-app` (:112): own-app compares an {app_id} PATH param
    # (this file :40, _scope_violation :337-340) and this route has no {app_id}
    # segment — the slug is the only path param. The App check lives in the
    # router instead (routers/workflows_domains/workflow_by_slug.py): add_to_app_id
    # must equal the key's app_id, plus the hijack guard (an existing slug must
    # already be in the App's allowed_workflow_ids), which is strictly stronger
    # than own-app. Unmatched deploy tokens still default-deny (check_deploy_token_scope).
    ("PUT", "/v1/road/by-slug/{slug:seg}", "none"),
    ("GET", "/v1/road/by-slug/{slug:seg}", "none"),
    ("GET", "/v1/apps/{app_id}/ephemeral", "own-app"),
    ("POST", "/v1/apps/{app_id}/ephemeral", "own-app"),
    # GX.S6 — per-app storage scopes. ``app_id`` must equal the key's app_id
    # (own-app). The object-key tail after ``objects/`` may contain slashes,
    # so it is matched as a path param (``{object_key:path}``) rather than an
    # int. ``/v1/storage/scopes/stack/...`` is deliberately NOT listed — a
    # stack scope is denied to app keys (unmatched -> deny).
    ("POST", "/v1/storage/scopes/app/{app_id}/links", "own-app"),
    ("GET", "/v1/storage/scopes/app/{app_id}/objects", "own-app"),
    ("DELETE", "/v1/storage/scopes/app/{app_id}/objects/{object_key:path}", "own-app"),
    # GX.G2.s2b — app surface per docs/build-on-mod/APP-API-BRIEF.md.
    # POST fan-out only (the inbox read/mark/delete routes are
    # user-session routes). Handlers are tenant-scoped via the key
    # owner's tenant (require_bearer_or_api_key resolves app keys to
    # the owning user).
    ("POST", "/v1/notifications", "none"),
    # Scheduled HTTP triggers (routers/http_triggers.py; OZ-F3/OZ-F4 renamed the
    # public mount to /v1/monkeys, so the family is /v1/monkeys/triggers under /v1) — the full documented set in the brief's "Scheduled
    # HTTP Triggers" section.
    ("GET", "/v1/monkeys/triggers", "none"),
    ("POST", "/v1/monkeys/triggers", "none"),
    ("GET", "/v1/monkeys/triggers/{trigger_id}", "none"),
    ("PATCH", "/v1/monkeys/triggers/{trigger_id}/pause", "none"),
    ("PATCH", "/v1/monkeys/triggers/{trigger_id}/resume", "none"),
    ("POST", "/v1/monkeys/triggers/{trigger_id}/run", "none"),
    ("GET", "/v1/monkeys/triggers/{trigger_id}/runs", "none"),
    ("DELETE", "/v1/monkeys/triggers/{trigger_id}", "none"),
    # BUILD-REPORTBACK-PERSON-1129 (design OQ-3 = A) — the SECOND hop of a
    # delegated job: the manager's App starts the report-back run for the
    # stack its App is bound to. Path-level kind (no {service} segment in the
    # path), so the pin is the path stack == the App's own target stack.
    ("POST", "/v1/stacks/{stack_id}/on-behalf-of/report-back/runs",
     "app-stack-path"),
    # BUILD-DOROTHY5-APP-KEY-NODE-AUTHORING-113 [V:1.1.3] - an app key registers
    # (create/list) nodes it owns and shares them with its tenant. Create and
    # list are `none` kind (the handler pins app ownership: the new row is
    # stamped from the key's own app, never from the body, and the list only
    # returns that app's rows). Share is `app-node`: the {node_id} must be a
    # node this very app created, inside the app's tenant.
    ("POST", "/v1/node-authoring/app-nodes", "none"),
    ("GET", "/v1/node-authoring/app-nodes", "none"),
    ("POST", "/v1/node-authoring/app-nodes/{node_id}/share", "app-node"),
) + STACK_CALL_RULES

_INT = r"(?P<{name}>\d+)"

_MAX_FOLDER_WALK_DEPTH = 8
_AUDIT_COOLDOWN_SECONDS = 60.0

# FIX-SCARECROW-SMALL-ASKS-113 [V:1.1.3] (Scarecrow ask 1) — the stack-call
# route answers an APP key calling a stack the App is not bound to with a plain
# sentence instead of the machine token. Status stays 403, the audit row and
# its machine-readable `reason` are unchanged, and the sentence names no ids,
# tenants or stacks, so nothing about the other stack leaks. Stated side
# effect: main.py's c14a handler emits the `code` key only for a snake_case
# string detail, so these stack-call denials now answer with `detail` alone
# (no `code`); every other denial class keeps its token + `code`.
STACK_CALL_DENIED_SENTENCE = (
    "this key is bound to an app and cannot call this stack; "
    "use a personal user key"
)


class _Rule(NamedTuple):
    method: str
    regex: re.Pattern
    resource_kind: str
    param_names: tuple
    template: str


_PARAM_RE = r"\{(\w+)(?::(path|seg|opt))?\}"


def _compile_rule(method: str, template: str, resource_kind: str) -> _Rule:
    # ``{name}`` -> a positive int (ids); ``{name:path}`` -> any non-empty
    # tail including slashes (storage object keys); ``{name:seg}`` -> exactly
    # one non-empty segment (no slash); trailing ``/{name:opt}`` -> optional
    # slash-prefixed tail.
    names = tuple(re.findall(_PARAM_RE, template))
    names = tuple(n for n, _k in names)
    opt = re.search(r"/\{(\w+):opt\}$", template)
    if opt:
        template = template[:opt.start()]

    def _sub(m):
        if m.group(2) == "path":
            return f"(?P<{m.group(1)}>.+)"
        if m.group(2) == "seg":
            return f"(?P<{m.group(1)}>[^/]+)"
        return _INT.format(name=m.group(1))

    pattern = re.sub(_PARAM_RE, _sub, template)
    if opt:
        pattern += f"(?:/(?P<{opt.group(1)}>.+))?"
    return _Rule(method, re.compile(f"^{pattern}$"), resource_kind, names,
                 template if not opt else template + "/{" + opt.group(1) + ":opt}")


_RULES: tuple = tuple(
    _compile_rule(m, t, k) for (m, t, k) in APP_SCOPE_ALLOWLIST
)

# =============================================================================
# 30.6.3 (2400GX-c3-J2) — per-stack DEPLOY-token route scope (default deny).
#
# A deploy token is an ApiKey row whose ``deploy_token_stack_id`` is set; its
# scopes live in ``capability_scope`` as ``"stack:<scope>"`` entries drawn
# from models.API_KEY_DEPLOY_TOKEN_SCOPES. Unlike an app key it owns NO app —
# it owns ONE STACK, so every route it may hit is pinned to that stack
# (resource_kind ``own-stack``: the ``{stack_id}`` path param must equal the
# key row's ``deploy_token_stack_id``; the stack id is NEVER read from the
# body or the query).
#
# Lead-vet scope table (S4 own-stack pin, S15 human-only deploy-token
# management routes stay off-list, S3 default-deny):
#   deploy        POST /v1/stacks/{stack_id}/deploy
#                 POST /v1/stacks/{stack_id}/revert
#   logs          POST /v1/stacks/{stack_id}/logs
#   backups:read  GET  /v1/stacks/{stack_id}/backups
#   backups:run   POST /v1/stacks/{stack_id}/backup
#   seed          POST /v1/stacks/{stack_id}/seed
#                 POST /v1/stacks/{stack_id}/seed/{seed_id}/parts
#                 POST /v1/stacks/{stack_id}/seed/{seed_id}/commit
#   implicit      GET  /v1/stacks/{stack_id}   (every token, always)
#
# Anything else — including /v1/stacks/{stack_id}/deploy-tokens (J3, human-
# only), every non-stack route, a request with no request context, a key that
# is BOTH app-bound and stack-pinned, and a token carrying no recognised
# scope — is DENIED (fail closed).
# =============================================================================

STACK_SCOPE_ALLOWLIST: dict = {
    "deploy": (
        ("POST", "/v1/stacks/{stack_id}/deploy", "own-stack"),
        ("POST", "/v1/stacks/{stack_id}/revert", "own-stack"),
    ),
    "logs": (
        ("POST", "/v1/stacks/{stack_id}/logs", "own-stack"),
    ),
    "backups:read": (
        ("GET", "/v1/stacks/{stack_id}/backups", "own-stack"),
    ),
    "backups:run": (
        ("POST", "/v1/stacks/{stack_id}/backup", "own-stack"),
    ),
    "seed": (
        ("POST", "/v1/stacks/{stack_id}/seed", "own-stack"),
        ("POST", "/v1/stacks/{stack_id}/seed/{seed_id:seg}/parts", "own-stack"),
        ("POST", "/v1/stacks/{stack_id}/seed/{seed_id:seg}/commit", "own-stack"),
    ),
}

# back-compat alias (old tests/callers stay green) — the SAME object.
DEPLOY_TOKEN_SCOPE_RULES: dict = STACK_SCOPE_ALLOWLIST

STACK_KEY_SCOPE_PREFIX = "stack:"
STACK_KEY_SCOPES: frozenset = frozenset(
    {"deploy", "logs", "backups:read", "backups:run", "seed"})

# The full request-side entries: a stack scope is ONLY an exact member of this
# set. Other "stack:<x>" entries (the platform capability "stack:author") are
# ORDINARY scopes and pass through the general machinery untouched.
_STACK_SCOPE_ENTRY_NAMES: frozenset = frozenset(
    STACK_KEY_SCOPE_PREFIX + name for name in STACK_KEY_SCOPES)

_DEPLOY_TOKEN_IMPLICIT: tuple = (
    _compile_rule("GET", "/v1/stacks/{stack_id}", "own-stack"),
)

_DEPLOY_TOKEN_RULES_BY_SCOPE: dict = {
    scope: tuple(_compile_rule(m, t, k) for (m, t, k) in rules)
    for scope, rules in STACK_SCOPE_ALLOWLIST.items()
}


def stack_key_route_rules() -> tuple:
    """Compiled gate-route set for a stack-pinned key (single source for the
    router-wide gate in dependencies.py).

    Exactly six templates: the implicit ``GET /v1/stacks/{stack_id}`` plus the
    five operational gate routes (deploy, revert, logs, backup, backups). The
    seed routes are NOT part of the gate set (they are scope-allowed, not
    gate-protected), and the human-only ``/deploy-tokens*`` routes are on no
    list at all.
    """
    return (
        _DEPLOY_TOKEN_IMPLICIT[0],
        *(_compile_rule(m, t, k)
          for scope in ("deploy", "logs", "backups:read", "backups:run")
          for (m, t, k) in STACK_SCOPE_ALLOWLIST[scope]),
    )

# Audit-flood guard: at most one AUTH_APP_SCOPE_DENIED per (key, route) per
# minute. In-process dict — a restart simply resets the clock.
_audit_last_emitted: dict = {}


def _audit_throttled(key: str) -> bool:
    """Return True when the audit event for this key+route may fire now."""
    now = time.monotonic()
    last = _audit_last_emitted.get(key)
    if last is not None and now - last < _AUDIT_COOLDOWN_SECONDS:
        return False
    _audit_last_emitted[key] = now
    return True


def _request_path(request) -> str:
    """Best-effort path extraction that works for real Starlette Requests,
    scope dicts, and simple fakes used by the unit tests."""
    url = getattr(request, "url", None)
    if url is not None and getattr(url, "path", None):
        return url.path
    scope = getattr(request, "scope", None) or {}
    if isinstance(scope, dict) and scope.get("path"):
        return scope["path"]
    if hasattr(request, "path"):
        return request.path
    return ""


def _request_method(request) -> str:
    m = getattr(request, "method", None)
    if m:
        return str(m).upper()
    scope = getattr(request, "scope", None) or {}
    if isinstance(scope, dict) and scope.get("method"):
        return str(scope["method"]).upper()
    return ""


def _record_denial(db, request, api_key, template: Optional[str], reason: str,
                   tenant_id: Optional[int] = None, *,
                   extra: Optional[dict] = None) -> None:
    """The audit/log half of a denial (BUILD-APPKEY-RUN-ENDPOINTS-1130: split
    out of :func:`_deny` so a caller that must answer 404 instead of 403 - an
    in-scope resource that is not THIS key's - can record the same throttled
    AUTH_APP_SCOPE_DENIED row without the 403)."""
    route = template or _request_path(request)
    # FIX-DENY-AUDIT-ROLLBACK-500: read every key attribute BEFORE the audit
    # try. A failed audit insert expires the ORM key object; re-reading it
    # from the rollback-only session raised PendingRollbackError (a 500 where
    # this 403 is required). Ids only — never key material.
    key_id = api_key.id
    key_app_id = getattr(api_key, "app_id", None)
    key_user_id = getattr(api_key, "user_id", None)
    throttle_key = f"{key_id}|{route}"
    if _audit_throttled(throttle_key):
        try:
            import models  # local import — models import is heavy at module load
            # audit_events.tenant_id FKs tenants: the 0 sentinel has no row, so
            # resolve the KEY OWNER's tenant (never another tenant's data) and
            # skip the write when it cannot be resolved.
            audit_tenant = tenant_id or getattr(getattr(api_key, "user", None),
                                                "tenant_id", None)
            if audit_tenant is None and key_user_id is not None:
                row = (db.query(models.User.tenant_id)
                       .filter(models.User.id == key_user_id).first())
                audit_tenant = row[0] if row else None
            if audit_tenant is None:
                logger.warning(
                    "app-key scope denial (audit skipped: tenant unresolved): "
                    "key=%s route=%s reason=%s",
                    key_id, route, reason,
                )
            else:
                details = {
                    "api_key_id": key_id,
                    "app_id": key_app_id,
                    "route": route,
                    "reason": reason,
                }
                if extra:
                    details.update(extra)
                db.add(models.AuditEvent(
                    tenant_id=audit_tenant,
                    user_id=key_user_id,
                    event_name=models.AuditAction.AUTH_APP_SCOPE_DENIED.value,
                    details=details,
                ))
                db.commit()
        except Exception:  # audit failures must not break the 403
            try:
                db.rollback()  # first: the session must stay usable for the caller
            except Exception:
                logger.warning(
                    "app-key scope denial (audit rollback failed): key=%s route=%s",
                    key_id, route,
                )
            logger.warning(
                "app-key scope denial (audit write failed): key=%s route=%s reason=%s",
                key_id, route, reason,
            )
    logger.info(
        "app-key scope denied: key=%s app=%s route=%s reason=%s",
        key_id, key_app_id, route, reason,
    )


def _deny(db, request, api_key, template: Optional[str], reason: str,
          tenant_id: Optional[int] = None, *,
          detail: str = "app_key_scope_denied",
          extra: Optional[dict] = None) -> None:
    """Record the throttled denial, then answer 403 (today's behaviour)."""
    _record_denial(db, request, api_key, template, reason, tenant_id,
                   extra=extra)
    raise HTTPException(status_code=403, detail=detail)


# =============================================================================
# BUILD-APPKEY-RUN-ENDPOINTS-1130 [V:1.1.2] — the app-key twin route class.
#
# Same shape as the pre-existing `_ProgrammaticRunRoute` in the road router
# (the POST .../workflow-versions/{id}/run twin): a
# route that matches ONLY a request carrying an X-API-Key and NO Authorization
# header, so the ORIGINAL bearer-only route keeps every status code + body
# byte-for-byte for bearer callers (and for an api-key Bearer token, which
# carries an Authorization header and therefore never reaches the twin).
# =============================================================================
from fastapi.routing import APIRoute as _APIRoute
from starlette.routing import Match as _Match


def _app_key_credential_scope(scope) -> bool:
    """True when the raw ASGI scope carries an X-API-Key and no Authorization."""
    headers = {k.decode("latin-1").lower(): v.decode("latin-1")
               for k, v in scope.get("headers", [])}
    if headers.get("authorization"):
        return False
    return bool(headers.get("x-api-key"))


class AppKeyCredentialRoute(_APIRoute):
    """Route class: matches only an X-API-Key request with no bearer header."""
    def matches(self, scope):
        _outcome, _child = super().matches(scope)
        if _outcome == _Match.FULL and not _app_key_credential_scope(scope):
            return _Match.NONE, {}
        return _outcome, _child


def _as_id_list(value) -> list:
    if not value:
        return []
    out = []
    for v in value if isinstance(value, (list, tuple)) else [value]:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            continue
    return out


def _cog_in_allowed_folders(db, cog_id: int, allowed_folder_ids: list,
                            tenant_id=None) -> bool:
    """True when cog_id is a LIVE tenant-pinned allowed folder or a live,
    tenant-pinned descendant of one.

    Walks Cog.parent_id upward, depth-bounded (8) so a pathological or cyclic
    tree cannot loop. F-24 (12-01): EVERY row the walk reads — the leaf AND
    every ancestor, including the one that matches the allowlist — is TENANT-
    PINNED (when ``tenant_id`` is given) and NOT soft-deleted, so a foreign-
    tenant or deleted ancestor can no longer make an id look in-scope: the pin
    is the whole chain, not just the leaf.
    """
    if not allowed_folder_ids:
        return False
    import models

    def _live_parent(node):
        q = db.query(models.Cog.parent_id).filter(
            models.Cog.id == node,
            models.Cog.deleted_at.is_(None),
        )
        if tenant_id is not None:
            q = q.filter(models.Cog.tenant_id == tenant_id)
        return q.first()

    row = _live_parent(cog_id)
    if row is None:
        return False
    if cog_id in allowed_folder_ids:
        return True
    current = row[0]
    for _ in range(_MAX_FOLDER_WALK_DEPTH):
        if current is None:
            return False
        prow = _live_parent(current)
        if prow is None:
            return False          # deleted / foreign ancestor: chain broken
        if current in allowed_folder_ids:
            return True
        current = prow[0]
    return False


def _workflow_in_tenant(db, workflow_id, tenant_id) -> bool:
    import models
    return (db.query(models.Workflow.id)
            .filter(models.Workflow.id == workflow_id,
                    models.Workflow.tenant_id == tenant_id)
            .first()) is not None


# =============================================================================
# BUILD-APPKEY-RUN-ENDPOINTS-1130 [V:1.1.2] — per-KEY ownership of a run.
#
# The funnel above answers the App question (allowed_workflow_ids -> 403
# app_key_scope_denied). These answer the NARROWER question the run panels,
# cancel and the output reads need: was THIS run started by THIS key? A run
# of an allowed workflow that another user (or another key) started must look
# ABSENT, not forbidden - so the callers answer 404 with their existing not-
# found body, never 403. Denials are audited through the SAME throttled
# AUTH_APP_SCOPE_DENIED writer as the 403 path (`_record_denial`).
#
# The marker is `workflow_runs.initiated_by_api_key_id` (plain int, NO FK,
# additive migration 20261130a, no backfill). Rows written before that step
# carry NULL and fall back to the only identity the row already carries:
# `triggered_by_user_id` == the key's backing service user AND the run's
# workflow inside the App's allowed_workflow_ids. That fallback is a
# documented widening INSIDE one App (two keys of one App share its service
# user), never across Apps or tenants; once the column lands, rows are per-key.
# =============================================================================


def app_key_row_of_request(db, request) -> Optional["models.ApiKey"]:
    """The APP-bound ApiKey row that authorised this request, else None.

    Same two sources routers/workflows_domains/workflow_by_slug.py:_authorising_key
    already uses: the contextvar `utils.request_principal.get_api_key()` (visible
    from an async handler) and the `request.state._api_key_policy_enforced_id`
    marker the SAME funnel writes for a SYNC handler FastAPI runs in the threadpool.
    Never a header re-parse, never the body. A non-app key (app_id NULL) returns
    None - this answers "is this an App key?", which is what decides whether a
    run panel / output read is the App surface at all.
    """
    import models
    from utils.request_principal import get_api_key
    row = get_api_key()
    if row is None:
        state = getattr(request, "state", None)
        key_id = getattr(state, "_api_key_policy_enforced_id", None)
        if key_id is None:
            return None
        row = (db.query(models.ApiKey)
               .filter(models.ApiKey.id == int(key_id),
                       models.ApiKey.deleted_at.is_(None)).first())
    if row is None or getattr(row, "app_id", None) is None:
        return None
    return row


def app_key_for_handler() -> Optional["models.ApiKey"]:
    """The APP-bound ApiKey the current handler must treat itself as, else None.

    Two sources, in order: the auth contextvar (`utils.request_principal.get_api_key`,
    visible from an ASYNC handler) and the explicit hand-down an app-key route
    twin makes (`set_app_run_key` - needed because a SYNC handler FastAPI runs in
    the threadpool cannot see the contextvar, documented at
    routers/workflows_domains/workflow_by_slug.py:_authorising_key). A bearer
    caller has neither -> None -> every caller's verdict stays today's.
    """
    from utils.request_principal import get_api_key, get_app_run_key
    row = get_api_key() or get_app_run_key()
    if row is None or getattr(row, "app_id", None) is None:
        return None
    return row


def run_owner_api_key_id(db, request) -> Optional[int]:
    """The id of the API key that authorised this request (any kind), or None.

    Used to stamp `workflow_runs.initiated_by_api_key_id` when a run is created:
    read from what auth already resolved (see :func:`app_key_row_of_request`),
    never from the body or a query param, so a client cannot claim another key's
    run. A bearer/system caller resolves None -> the column stays NULL.
    """
    import models
    from utils.request_principal import get_api_key
    row = get_api_key()
    key_id = getattr(row, "id", None)
    if key_id is None:
        key_id = getattr(getattr(request, "state", None),
                         "_api_key_policy_enforced_id", None)
    try:
        return int(key_id) if key_id is not None else None
    except (TypeError, ValueError):
        return None


def app_key_workflow_allowed(db, request, workflow_id) -> bool:
    """True when the App key that authorised this request lists `workflow_id`.

    The App's ``allowed_workflow_ids`` IS the execute decision for an App
    (owner decision 11-30: workflow 9 version 8 must be startable when workflow
    9 is in the App's list) - the per-user resource grant cannot express it,
    because the App's backing service user holds no grant on the owner's
    workflow. Re-read here from the resolved key row + the App row (never a
    body field), so a handler can admit that verdict for an app key ONLY while
    the tenant pin and the funnel's own scope check stay in force.
    """
    api_key = app_key_row_of_request(db, request)
    if api_key is None:
        return False
    import models
    app = (db.query(models.App)
           .filter(models.App.id == api_key.app_id).first())
    if app is None or app.deleted_at is not None or app.status != "active":
        return False
    allowed = set(_as_id_list(app.allowed_workflow_ids))
    return workflow_id is not None and int(workflow_id) in allowed


def enforce_app_key_run_access(db, request, current_user, run_id: int,
                               template: str) -> None:
    """Run-panel gate for an APP key: the run must be one THIS key started.

    No-op for every other caller (bearer session, non-app key, service caller
    without an app) - their behaviour is byte-identical to today's. For an App
    key the funnel has already admitted the route + the App's
    ``allowed_workflow_ids`` (403 ``app_key_scope_denied`` outside scope,
    unchanged HERE); this narrows to the run: the run's workflow must be in the
    App's list (re-verified HERE from the ROW, so a path param cannot name a
    foreign run) and the run must be one this key started. A run that fails
    either answers the route's OWN 404 (never 403 - existence must not leak:
    IDOR by run id, cross-tenant, another App's key all look identical to a
    missing run) and records the throttled AUTH_APP_SCOPE_DENIED row.
    """
    api_key = app_key_row_of_request(db, request)
    if api_key is None:
        return
    import models
    run = (db.query(models.WorkflowRun)
           .filter(models.WorkflowRun.id == int(run_id),
                   models.WorkflowRun.deleted_at.is_(None)).first())
    if run is None:
        _record_denial(db, request, api_key, template, "run_not_found",
                       getattr(current_user, "tenant_id", None))
        raise HTTPException(status_code=404, detail="Workflow run not found")
    app = (db.query(models.App)
           .filter(models.App.id == api_key.app_id).first())
    allowed = set(_as_id_list(getattr(app, "allowed_workflow_ids", None))) \
        if app is not None else set()
    if (run.workflow_id is None or int(run.workflow_id) not in allowed
            or not run_started_by_key(db, api_key, int(run_id))):
        audit_app_key_denial(
            db, request, api_key, "run_not_started_by_key", template,
            tenant_id=getattr(current_user, "tenant_id", None),
            extra={"run_id": int(run_id)})
        raise HTTPException(status_code=404, detail="Workflow run not found")


def output_owned_by_key(db, api_key, tenant_id: int, content_hash: str) -> bool:
    """True when `content_hash` is an output of a run THIS key started.

    Mirrors crud.files.get_output_run_ids_for_key (the tenant-scoped blob
    lookup the route already uses) and then applies
    :func:`run_started_by_key` to every run that wrote the blob. A blob no
    run in the tenant references has no per-key owner -> False (fail closed).
    """
    from crud.files import get_output_run_ids_for_key
    run_ids = get_output_run_ids_for_key(db, tenant_id, content_hash)
    return any(run_started_by_key(db, api_key, rid) for rid in run_ids)


def cog_owned_by_key(db, api_key, tenant_id: int, cog_id: int) -> bool:
    """True when the Cog's bytes belong to a run THIS key started.

    Cog -> File row (crud.workflows_domains_workflows.get_file_by_cog_id, the
    same lookup the run-input path uses) -> the runs that carry that file
    (crud.files.get_run_ids_for_file) -> :func:`run_started_by_key`. A cog with
    no File row (a folder, an un-uploaded placeholder) has no run owner -> False.
    """
    from crud.workflows_domains_workflows import get_file_by_cog_id
    from crud.files import get_run_ids_for_file
    file_record = get_file_by_cog_id(db, cog_id, tenant_id)
    if file_record is None:
        return False
    return any(run_started_by_key(db, api_key, rid)
               for rid in get_run_ids_for_file(db, file_record.id))


def run_started_by_key(db, api_key, run_id: int) -> bool:
    """True when `run_id`'s row proves THIS api key started it.

    Strict when the marker exists; the legacy NULL fallback (above) otherwise.
    A missing/deleted run row is False (fail closed).
    """
    import models
    run = (db.query(models.WorkflowRun)
           .filter(models.WorkflowRun.id == int(run_id),
                   models.WorkflowRun.deleted_at.is_(None))
           .first())
    if run is None:
        return False
    marker = getattr(run, "initiated_by_api_key_id", None)
    if marker is not None:
        return int(marker) == int(api_key.id)
    key_user_id = getattr(api_key, "user_id", None)
    if key_user_id is None or run.triggered_by_user_id is None:
        return False
    if int(run.triggered_by_user_id) != int(key_user_id):
        return False
    app = (db.query(models.App)
           .filter(models.App.id == api_key.app_id).first())
    if app is None:
        return False
    allowed = set(_as_id_list(app.allowed_workflow_ids))
    return run.workflow_id is not None and int(run.workflow_id) in allowed


# =============================================================================
# 12-09 (RTL.7c, 1.1.5) - a plain USER API key on the run panels + output reads.
#
# The Scarecrow manager starts its referee run with a plain user key
# (api_keys.app_id NULL) - the run-start twin takes any key - but the five
# run-panel twins and the two output twins were App-key-only, so every poll
# answered 401. REVIEW-APPKEY-RUN-ENDPOINTS-1130 (R-2) kept that 401 on purpose:
# falling through to the bearer handler would have let a read-only or
# capability-scoped user key reach the cancel mutation (the handler only checks
# `view`). The helpers below widen the surface WITHOUT that hole:
#
#   * view: only runs THIS key started, or runs THIS key's USER started (the user
#     may read their own run with a session anyway: resource_permissions.is_own_run);
#     a run anyone else started, or in another tenant, answers the route's own 404;
#   * cancel: only a run THIS key started (marker == key id, or the legacy NULL
#     marker with the same user), never for a read-only key and never for a key
#     whose capability_scope lacks WORKFLOW:execute;
#   * the key's own capability_scope / read-only limits are honoured (the same
#     resource_permissions._api_key_scope_allows rule authorize() applies);
#   * the platform setting workflow_runs.user_key_run_access (default ON) switches
#     the whole thing off again: today's 401 comes back (rollback without a deploy).
# App keys are untouched: every helper above this block still serves them.
# =============================================================================
def user_key_run_access_enabled(db) -> bool:
    """The rollback switch. Fails CLOSED: any error reading it means 'off'."""
    try:
        from services import platform_settings as _psr
        return bool(_psr.get_setting("workflow_runs.user_key_run_access", db))
    except Exception:  # noqa: BLE001 - a settings failure must never widen access
        return False


def user_key_row_of_request(db, request) -> Optional["models.ApiKey"]:
    """The plain USER ApiKey row (app_id NULL) that authorised this request, else None.

    Same two sources as :func:`app_key_row_of_request` (the auth contextvar, then the
    `request.state._api_key_policy_enforced_id` marker both auth funnels write for every
    key), but it answers the OTHER question: "is this a plain user key?". An App key
    returns None here (it has its own surface), and so does a Bearer-only request.
    """
    import models
    from utils.request_principal import get_api_key
    row = get_api_key()
    if row is None:
        state = getattr(request, "state", None)
        key_id = getattr(state, "_api_key_policy_enforced_id", None)
        if key_id is None:
            return None
        row = (db.query(models.ApiKey)
               .filter(models.ApiKey.id == int(key_id),
                       models.ApiKey.deleted_at.is_(None)).first())
    if row is None or getattr(row, "app_id", None) is not None:
        return None
    return row


def user_key_scope_allows(api_key, resource_type_name: str, capability: str) -> bool:
    """The key's own read-only / capability_scope limits (resource_permissions rule)."""
    import models
    from resource_permissions import _api_key_scope_allows
    return _api_key_scope_allows(
        api_key, getattr(models.ResourceType, resource_type_name), capability)


def user_key_started_run(db, api_key, run_id: int) -> bool:
    """True when THIS plain user key started `run_id` (strict marker; legacy NULL marker
    falls back to the key's user, tenant-bounded). Missing/deleted run -> False."""
    import models
    run = (db.query(models.WorkflowRun)
           .filter(models.WorkflowRun.id == int(run_id),
                   models.WorkflowRun.deleted_at.is_(None)).first())
    if run is None:
        return False
    marker = getattr(run, "initiated_by_api_key_id", None)
    if marker is not None:
        return int(marker) == int(api_key.id)
    key_user_id = getattr(api_key, "user_id", None)
    return (key_user_id is not None and run.triggered_by_user_id is not None
            and int(run.triggered_by_user_id) == int(key_user_id)
            and _same_tenant(db, api_key, run))


def _same_tenant(db, api_key, run) -> bool:
    import models
    user = db.query(models.User).filter(models.User.id == api_key.user_id).first()
    return user is not None and run.tenant_id is not None \
        and int(user.tenant_id) == int(run.tenant_id)


def user_key_may_read_run(db, api_key, run_id: int) -> bool:
    """View verdict for a plain user key: the key started the run, or the key's USER did
    (same tenant). Anything else - another user's run, another tenant's - is False."""
    import models
    run = (db.query(models.WorkflowRun)
           .filter(models.WorkflowRun.id == int(run_id),
                   models.WorkflowRun.deleted_at.is_(None)).first())
    if run is None:
        return False
    if user_key_started_run(db, api_key, run_id):
        return True
    key_user_id = getattr(api_key, "user_id", None)
    return (key_user_id is not None and run.triggered_by_user_id is not None
            and int(run.triggered_by_user_id) == int(key_user_id)
            and _same_tenant(db, api_key, run))


def user_key_output_owned(db, api_key, tenant_id: int, content_hash: str) -> bool:
    """True when `content_hash` is an output of a run this plain user key (or its user) may read."""
    from crud.files import get_output_run_ids_for_key
    run_ids = get_output_run_ids_for_key(db, tenant_id, content_hash)
    return any(user_key_may_read_run(db, api_key, rid) for rid in run_ids)


def user_key_cog_owned(db, api_key, tenant_id: int, cog_id: int) -> bool:
    """True when the Cog's bytes belong to a run this plain user key (or its user) may read."""
    from crud.workflows_domains_workflows import get_file_by_cog_id
    from crud.files import get_run_ids_for_file
    file_record = get_file_by_cog_id(db, cog_id, tenant_id)
    if file_record is None:
        return False
    return any(user_key_may_read_run(db, api_key, rid)
               for rid in get_run_ids_for_file(db, file_record.id))


def audit_app_key_denial(db, request, api_key, reason: str,
                         template: Optional[str] = None,
                         tenant_id: Optional[int] = None,
                         extra: Optional[dict] = None) -> None:
    """Record a throttled AUTH_APP_SCOPE_DENIED row WITHOUT raising.

    For the in-scope-but-not-this-key denials the callers answer 404 with their
    existing not-found body (existence must never leak), so they cannot use
    :func:`_deny`, which raises 403. Same audit writer, same 60 s per key+route
    cooldown, same ids-only payload.
    """
    _record_denial(db, request, api_key, template, reason, tenant_id,
                   extra=extra)


NODE_APP_OWNER_KEY = "app_id"


def node_app_owner(node) -> Optional[int]:
    """The app id that created ``node`` via the app-key authoring route, else None.

    The stamp lives in the existing ``custom_metadata`` JSONB (no schema
    change). Only the app-nodes handler writes it; a malformed value reads as
    None (not owned by any app).
    """
    meta = getattr(node, "custom_metadata", None)
    if not isinstance(meta, dict):
        return None
    v = meta.get(NODE_APP_OWNER_KEY)
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v


def node_app_owner_filter(db, app_id: int):
    """SQL predicate: node rows stamped as created by ``app_id``.

    F-2 (review 1.1.3): JSONB containment (``custom_metadata @> {"app_id": N}``)
    instead of ``custom_metadata['app_id'].as_integer()`` - a cast of the whole
    stamp value raises on a wrong-typed or out-of-range stamp (-> 500 for every
    App of the tenant); containment is a pure comparison and cannot raise, and
    a stamp of another JSON type simply does not match. Non-Postgres dialects
    (unit-test fallback only) keep the typed index compare."""
    import models
    from sqlalchemy.dialects.postgresql import JSONB as _PgJSONB
    col = models.NodeDefinition.custom_metadata
    try:
        dialect = db.get_bind().dialect.name
    except Exception:  # noqa: BLE001
        dialect = "postgresql"
    if dialect == "postgresql":
        return col.cast(_PgJSONB).contains({NODE_APP_OWNER_KEY: int(app_id)})
    return col[NODE_APP_OWNER_KEY].as_integer() == int(app_id)


# 12-01.APP-HANDOFF-REVOKE [V:1.1.3] (F) — the tombstone's CAUSE key.
# Reserved (never written by the authoring route, never by a request body), so
# a soft-deleted node row carrying it was disabled by an APP revoke and the run
# path can name that cause in plain language.
NODE_APP_DISABLED_BY_KEY = "disabled_by_app_id"


def disable_app_nodes(db, app, *, actor_user_id=None, now=None, commit=True):
    """Bulk SOFT-disable of every node this App authored (12-01.APP-HANDOFF-REVOKE).

    Design F: revoking an App must not leave its nodes orphaned — an
    App-authored node that survives its App's revocation is a malicious node
    still runnable by the tenant. This reuses the EXISTING NodeDefinition
    soft-delete tombstone (``deleted_at`` + ``deleted_by_user_id``, the
    SoftDeleteWithActorMixin): nothing is hard-deleted, and every live palette
    / listing / scope lookup already hides the row (database.py's
    ``with_loader_criteria`` filter).

    Ownership is the JSONB containment predicate (``node_app_owner_filter``),
    so a wrong-typed stamp simply does not match and cannot raise; the tenant
    pin keeps another tenant's same-stamped row untouched.

    The tombstone names its cause: the reserved ``disabled_by_app_id`` key
    (the revoking App's id) rides ``custom_metadata``, which is what lets
    ``workflow_orchestrator._check_removed_node_definitions`` answer with the
    plain sentence instead of the generic "removed from MOD" wording.

    Re-enabling / re-installing the App NEVER re-enables these rows: nothing
    here clears ``deleted_at`` and this is the only writer, so the owner must
    re-author the nodes. Idempotent — already-disabled rows are skipped.

    Owns its commit by default (one transaction for the tombstones + the audit
    row). ``commit=False`` flushes only, so the caller (the revoke route) can
    commit the sweep TOGETHER with the app's own revoked status: one
    transaction, a failure rolls back both (review M2).

    Also cancels the revoked nodes' not-yet-started (PENDING / ASSIGNED) queue
    tasks so a queued task cannot start after the revoke (review M3).
    Returns {"disabled", "node_ids", "node_names", "audit", "tasks_cancelled"}.
    """
    import models
    from datetime import datetime, timezone
    now = now or datetime.now(timezone.utc)
    rows = (
        db.query(models.NodeDefinition)
        .execution_options(include_deleted=True)
        .filter(node_app_owner_filter(db, int(app.id)),
                models.NodeDefinition.tenant_id == app.tenant_id,
                models.NodeDefinition.deleted_at.is_(None))
        .all()
    )
    disabled, names = [], []
    for nd in rows:
        meta = dict(nd.custom_metadata or {})
        meta[NODE_APP_DISABLED_BY_KEY] = int(app.id)
        nd.custom_metadata = meta
        nd.deleted_at = now
        nd.deleted_by_user_id = actor_user_id
        db.add(nd)
        disabled.append(int(nd.id))
        names.append(nd.name or str(nd.id))
    audited = False
    if disabled:
        db.add(models.AuditEvent(
            tenant_id=app.tenant_id,
            user_id=actor_user_id,
            event_name="APP_NODES_DISABLED",
            details={
                "app_id": int(app.id),
                "slug": app.slug,
                "node_ids": sorted(disabled),
                "node_names": sorted(names),
                "reason": "app revoked",
            },
        ))
        audited = True
    cancelled = _cancel_queued_tasks_for_nodes(db, app.tenant_id, disabled, now)
    if commit:
        db.commit()
    else:
        db.flush()
    return {"disabled": len(disabled),
            "node_ids": sorted(disabled),
            "node_names": sorted(names),
            "audit": audited,
            "tasks_cancelled": cancelled}


def _cancel_queued_tasks_for_nodes(db, tenant_id, node_def_ids, now) -> int:
    """CANCEL the tenant's still-queued (PENDING / ASSIGNED, never RUNNING)
    ApiTaskQueue rows whose payload names one of ``node_def_ids``. Does not
    commit. Returns the number cancelled."""
    if not node_def_ids:
        return 0
    import models
    wanted = {str(i) for i in node_def_ids}
    rows = (
        db.query(models.ApiTaskQueue)
        .filter(models.ApiTaskQueue.tenant_id == tenant_id,
                models.ApiTaskQueue.status.in_(
                    (models.ApiTaskStatus.PENDING,
                     models.ApiTaskStatus.ASSIGNED)))
        .all()
    )
    n = 0
    for t in rows:
        pl = t.task_payload if isinstance(t.task_payload, dict) else {}
        nd = pl.get("node_data")
        if not isinstance(nd, dict):
            inner = pl.get("node_conf")
            nd = inner.get("node_data") if isinstance(inner, dict) else None
        def_id = nd.get("nodeDefinitionId") if isinstance(nd, dict) else None
        if def_id is not None and str(def_id) in wanted:
            t.status = models.ApiTaskStatus.CANCELLED
            t.completed_at = now
            db.add(t)
            n += 1
    return n


# F-5 (review 1.1.3): per-App capabilities, default OFF, stored in the App's
# existing forward_auth_config JSONB under the extra key "capabilities" (no
# migration; config_for() does not return it, so the ingress contract is
# unchanged). Set by PUT /v1/apps/{id}/capabilities (tenant admin).
APP_CAPABILITIES_KEY = "capabilities"
APP_CAPABILITY_NAMES = ("directory_read", "node_author")


def app_capability_enabled(app, name: str) -> bool:
    """True only when the App's config explicitly sets ``capabilities[name]``
    to the boolean True. A missing/odd/non-dict value is OFF (fail closed)."""
    raw = getattr(app, "forward_auth_config", None)
    if not isinstance(raw, dict):
        return False
    caps = raw.get(APP_CAPABILITIES_KEY)
    return isinstance(caps, dict) and caps.get(name) is True


def _app_cross_stack_grant_reason(db, app, params: dict, method) -> Optional[str]:
    """12-06.APP-STACKCALL-VIA-GRANT: an App may stack-call a stack other than
    its own target ONLY through a call grant naming that App on that stack
    (same tenant: the caller checked tenant + torn_down before calling here).
    Default-deny: no grant row, no covering rule, or a path that fails
    normalization -> ``stack_not_allowed`` (same sentence as before, nothing
    about the target is revealed). Path-level ``allowed_rules`` are applied
    HERE, strictly, in both observe and enforce mode."""
    import models
    from fastapi import HTTPException as _HTTPException
    from services import stack_call_grants as _G
    from services.stack_call_shared import _normalize_path
    try:
        sid = int(params["stack_id"])
        stack = (db.query(models.PersistentStack)
                 .filter(models.PersistentStack.id == sid).first())
        if stack is None or stack.tenant_id != app.tenant_id:
            return "stack_not_allowed"
        rows = _G._caller_rows(db, stack, "app", int(app.id))
        if not rows:
            return "stack_not_allowed"
        norm = _normalize_path(params.get("path") or "", "")
    except _HTTPException:
        return "stack_not_allowed"
    except (KeyError, TypeError, ValueError):
        return "stack_not_allowed"
    if not _G.grants_allow(rows, params.get("service"), method, norm):
        return "stack_not_allowed"
    return None


def _scope_violation(db, app, kind: str, params: dict, own_app_id,
                     tenant_id=None, *, pinned_stack_id=None,
                     method=None) -> Optional[str]:
    """Per-kind scope check body. Returns the denial reason, or None if allowed.

    ``pinned_stack_id`` is the stack-key own-stack pin (the key row's
    ``deploy_token_stack_id``); it is only consulted by the ``own-stack`` kind.
    """
    import models
    if kind == "none":
        return None
    if kind == "own-stack":
        # The pin is the ROW COLUMN, never a scope string; the stack id is
        # read ONLY from the matched path param (never body/query). A None
        # pin fails closed; a non-int path param is denied.
        if pinned_stack_id is None:
            return "not_your_stack"
        try:
            sid = int(params["stack_id"])
        except (KeyError, TypeError, ValueError):
            return "not_your_stack"
        if sid != pinned_stack_id:
            return "not_your_stack"
        return None
    if kind == "own-app":
        if int(params["app_id"]) != own_app_id:
            return "foreign_app_id"
        return None
    if kind == "workflow":
        allowed = set(_as_id_list(app.allowed_workflow_ids))
        if int(params["workflow_id"]) not in allowed:
            return "workflow_not_allowed"
        return None
    if kind == "version":
        allowed = set(_as_id_list(app.allowed_workflow_ids))
        row = (
            db.query(models.WorkflowVersion.workflow_id)
            .filter(models.WorkflowVersion.id == int(params["version_id"]))
            .first()
        )
        if row is None or row[0] not in allowed:
            return "version_workflow_not_allowed"
        if tenant_id is not None and not _workflow_in_tenant(db, row[0], tenant_id):
            return "version_workflow_not_allowed"
        return None
    if kind == "run":
        allowed = set(_as_id_list(app.allowed_workflow_ids))
        row = (
            db.query(models.WorkflowRun.workflow_id)
            .filter(models.WorkflowRun.id == int(params["run_id"]))
            .first()
        )
        if row is None or row[0] not in allowed:
            return "run_workflow_not_allowed"
        if tenant_id is not None and not _workflow_in_tenant(db, row[0], tenant_id):
            return "run_workflow_not_allowed"
        return None
    if kind == "cog":
        folders = _as_id_list(app.allowed_folder_ids)
        if not _cog_in_allowed_folders(db, int(params["cog_id"]), folders,
                                       tenant_id):
            return "cog_not_in_allowed_folder"
        return None
    if kind == "app-stack-path":
        # BUILD-REPORTBACK-PERSON-1129 (design OQ-3 = A) — the report-back
        # second hop: same stack pin as ``app-stack``, but the route path
        # carries no {service} segment, so the service check does not apply.
        try:
            sid = int(params["stack_id"])
        except (KeyError, TypeError, ValueError):
            return "stack_not_allowed"
        if sid != getattr(app, "stack_id", None) or \
                getattr(app, "target_kind", None) != "stack-service":
            return "stack_not_allowed"
        return None
    if kind == "app-stack":
        try:
            sid = int(params["stack_id"])
        except (KeyError, TypeError, ValueError):
            return "stack_not_allowed"
        stack = (
            db.query(models.PersistentStack)
            .filter(models.PersistentStack.id == sid)
            .first()
        )
        if (stack is None or getattr(stack, "status", None) == "torn_down"
                or stack.tenant_id != app.tenant_id):
            return "stack_not_allowed"
        if getattr(app, "target_kind", None) != "stack-service" \
                or app.stack_id != sid:
            # not the App's own target: only via a call grant naming this App
            return _app_cross_stack_grant_reason(db, app, params, method)
        if params.get("service") != app.stack_service:
            return "stack_service_not_allowed"
        return None
    if kind == "app-node":
        # BUILD-DOROTHY5-APP-KEY-NODE-AUTHORING-113 [V:1.1.3] - the node must
        # be one THIS app created (custom_metadata.app_id, stamped by the
        # app-nodes handler) and live in the app's own tenant. Unknown,
        # foreign-app, user-made (no stamp) and other-tenant nodes all answer
        # the same denial so existence never leaks.
        try:
            nid = int(params["node_id"])
        except (KeyError, TypeError, ValueError):
            return "node_not_allowed"
        node = (db.query(models.NodeDefinition)
                .filter(models.NodeDefinition.id == nid,
                        models.NodeDefinition.deleted_at.is_(None))
                .first())
        if (node is None or own_app_id is None
                or node_app_owner(node) != int(own_app_id)
                or node.tenant_id is None
                or node.tenant_id != getattr(app, "tenant_id", None)):
            return "node_not_allowed"
        return None
    return None


def check_scope_for_app(db, app, rule_kind: str, path_params: dict,
                        request=None) -> None:
    """Enforce one rule kind against an App (no api-key row needed).

    Used by the stack-identity path. Also pins the target workflow to the
    App's tenant. Raises HTTPException(403, "app_key_scope_denied"); denials
    are audited via the same _deny as the app-key path (AUTH_APP_SCOPE_DENIED).
    """
    from types import SimpleNamespace
    shim = SimpleNamespace(id=getattr(app, "api_key_id", None),
                           app_id=getattr(app, "id", None), user_id=None)
    tenant_id = getattr(app, "tenant_id", None)
    if app is None or getattr(app, "deleted_at", None) is not None \
            or getattr(app, "status", None) != "active":
        _deny(db, request, shim, None, "app_missing_or_inactive", tenant_id)
    reason = _scope_violation(db, app, rule_kind, path_params or {},
                              getattr(app, "id", None), tenant_id,
                              method=(_request_method(request)
                                      if request is not None else None))
    if reason is not None:
        _deny(db, request, shim, None, reason, tenant_id)


def check_app_scope(db, request, api_key) -> None:
    """Enforce the app-key scope for one authenticated request.

    No-op when ``api_key`` is None or has no ``app_id`` (non-app key /
    Bearer session). Raises HTTPException(403, "app_key_scope_denied") on
    any violation.
    """
    if api_key is None or getattr(api_key, "app_id", None) is None:
        return

    import models

    app = db.query(models.App).filter(models.App.id == api_key.app_id).first()
    if app is None or app.deleted_at is not None or app.status != "active":
        _deny(db, request, api_key, None, "app_missing_or_inactive")
        return  # unreachable — _deny raises

    tenant_id = getattr(app, "tenant_id", None)

    path = _request_path(request)
    if path.endswith("/"):
        path = path.rstrip("/") or "/"
    method = _request_method(request)

    match = None
    for rule in _RULES:
        if rule.method != method:
            continue
        m = rule.regex.match(path)
        if m:
            match = (rule, m.groupdict())
            break
    if match is None:
        _deny(db, request, api_key, path, "route_not_allowed", tenant_id)
        return  # unreachable — _deny raises

    rule, params = match
    reason = _scope_violation(db, app, rule.resource_kind, params, api_key.app_id,
                              tenant_id, method=method)
    if reason is not None:
        # FIX-SCARECROW-SMALL-ASKS-113 (ask 1): the stack-call kinds answer a
        # plain sentence (see the constant's comment: 403 unchanged, audit
        # `reason` unchanged, nothing about the other stack named).
        _deny(db, request, api_key, rule.template, reason, tenant_id,
              detail=(STACK_CALL_DENIED_SENTENCE
                      if rule.resource_kind in ("app-stack", "app-stack-path")
                      else "app_key_scope_denied"))


def is_stack_pinned_key(api_key) -> bool:
    """True when the key row is a stack-pinned key (formerly: a deploy token).

    The pin is the ROW COLUMN (``deploy_token_stack_id``) — never a scope
    string: a scope names WHAT the key may do, it cannot name WHICH stack.
    """
    return api_key is not None and getattr(
        api_key, "deploy_token_stack_id", None) is not None


def stack_scopes_of(api_key) -> list:
    """Bare recognised stack-scope names of a key's ``capability_scope``.

    An entry counts ONLY when it is an exact member of
    ``{"stack:" + n for n in STACK_KEY_SCOPES}`` — other ``stack:<x>``
    entries (the platform capability ``stack:author``) are ORDINARY scopes
    and are not stack-key scopes. Fail closed: a non-list (JSONB null, a
    dict, a bare string) yields ``[]``; non-str entries are skipped.
    """
    raw = getattr(api_key, "capability_scope", None)
    if not isinstance(raw, list):
        return []
    out = []
    for entry in raw:
        if isinstance(entry, str) and entry in _STACK_SCOPE_ENTRY_NAMES:
            out.append(entry[len(STACK_KEY_SCOPE_PREFIX):])
    return out


def _deploy_token_scopes(api_key) -> list:
    """Back-compat alias of :func:`stack_scopes_of` (old tests/callers)."""
    return stack_scopes_of(api_key)


class StackKeyRequestError(ValueError):
    """Request-shape error for a stack-pinned-key capability_scope (pure).

    ``.code`` is a stable machine-readable reason; ``.message`` is prose.
    """
    code: str = ""
    message: str = ""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        self.message = message or code
        super().__init__(message or code)


def validate_stack_key_request(scopes, stack_id):
    """Pure (no DB) validation of a request-side ``capability_scope`` list.

    ``scopes`` — the requested capability_scope list (or None = not given);
    ``stack_id`` — the stack the request names (int) or None.

    Returns the normalised list (unchanged order) when the shape is sound, or
    None when no scopes were given. Raises :exc:`StackKeyRequestError` with
    ``.code``:

      invalid_stack_id            stack_id not a positive int (bool rejected)
      unknown_stack_scope         an entry that only case-insensitively
                                  matches a known stack scope ("Stack:Deploy"),
                                  or a non-str entry in a stack-scope shape
      duplicate_scope             the same entry twice
      stack_scope_mixed           a stack scope together with any non-stack
                                  scope (a pinned key carries ONLY stack:*)
      stack_scope_requires_stack_id  a stack scope with no stack_id
      stack_id_requires_stack_scope  a stack_id with no stack scope
    """
    if stack_id is not None:
        if isinstance(stack_id, bool) or not isinstance(stack_id, int) \
                or stack_id <= 0:
            raise StackKeyRequestError(
                "invalid_stack_id",
                "stack_id must be a positive integer")
    if scopes is None:
        return None
    if not isinstance(scopes, list):
        raise StackKeyRequestError(
            "invalid_stack_scope_list",
            "capability_scope must be a list of scope strings")

    seen = set()
    stack_entries = []
    other_entries = 0
    for entry in scopes:
        if not isinstance(entry, str):
            raise StackKeyRequestError(
                "unknown_stack_scope",
                "capability_scope entries must be strings")
        if entry in seen:
            raise StackKeyRequestError(
                "duplicate_scope",
                f"duplicate scope entry: {entry}")
        seen.add(entry)
        if entry in _STACK_SCOPE_ENTRY_NAMES:
            stack_entries.append(entry)
        elif entry.lower() in _STACK_SCOPE_ENTRY_NAMES:
            raise StackKeyRequestError(
                "unknown_stack_scope",
                f"stack scope must be exact lowercase: {entry}")
        else:
            other_entries += 1

    if stack_entries and other_entries:
        raise StackKeyRequestError(
            "stack_scope_mixed",
            "a stack-pinned key carries only stack:* scopes")
    if stack_entries and stack_id is None:
        raise StackKeyRequestError(
            "stack_scope_requires_stack_id",
            "a stack:* scope requires the stack it pins")
    if stack_id is not None and not stack_entries:
        raise StackKeyRequestError(
            "stack_id_requires_stack_scope",
            "a stack_id requires a stack:* scope")
    return list(scopes)


def check_stack_key_scope(db, request, api_key) -> None:
    """Enforce the stack-pinned-key (formerly deploy token) route scope.

    No-op for an ordinary key (``deploy_token_stack_id`` NULL and no stack
    scope). A NON-pinned key that carries an exact known stack scope is
    DENIED (``stack_scope_without_pin`` — the stack:* => pin cross-check).
    Raises HTTPException(403, "deploy_token_scope_denied") on every violation:
    no request context, a key that is both app-bound and stack-pinned, no
    recognised scope, an unmatched route, a route whose ``{stack_id}`` is not
    the key's own stack.
    """
    if api_key is None:
        return
    pinned = getattr(api_key, "deploy_token_stack_id", None) is not None
    if not pinned:
        # cross-check: a stack scope without a pin is a forged shape — deny.
        if stack_scopes_of(api_key):
            _deny(db, request, api_key, None, "stack_scope_without_pin",
                  detail="deploy_token_scope_denied",
                  extra=_deploy_token_extra(api_key))
        return

    if request is None:
        _deny(db, request, api_key, None, "no_request_context",
              detail="deploy_token_scope_denied",
              extra=_deploy_token_extra(api_key))
        return  # unreachable — _deny raises

    if getattr(api_key, "app_id", None) is not None:
        _deny(db, request, api_key, None, "deploy_token_with_app",
              detail="deploy_token_scope_denied",
              extra=_deploy_token_extra(api_key))
        return  # unreachable — _deny raises

    scopes = stack_scopes_of(api_key)
    if not scopes:
        _deny(db, request, api_key, None, "no_scopes",
              detail="deploy_token_scope_denied",
              extra=_deploy_token_extra(api_key))
        return  # unreachable — _deny raises

    path = _request_path(request)
    if path.endswith("/"):
        path = path.rstrip("/") or "/"
    method = _request_method(request)

    rules = list(_DEPLOY_TOKEN_IMPLICIT)
    for scope in scopes:
        rules.extend(_DEPLOY_TOKEN_RULES_BY_SCOPE[scope])

    match = None
    for rule in rules:
        if rule.method != method:
            continue
        m = rule.regex.match(path)
        if m:
            match = (rule, m.groupdict())
            break
    if match is None:
        _deny(db, request, api_key, path, "route_not_allowed",
              detail="deploy_token_scope_denied",
              extra=_deploy_token_extra(api_key))
        return  # unreachable — _deny raises

    rule, params = match
    reason = _scope_violation(db, None, rule.resource_kind, params, None,
                              None, pinned_stack_id=
                              api_key.deploy_token_stack_id)
    if reason is not None:
        _deny(db, request, api_key, rule.template, reason,
              detail="deploy_token_scope_denied",
              extra=_deploy_token_extra(api_key))
    return  # unreachable when denied — _deny raises


def _deploy_token_extra(api_key) -> dict:
    """Audit extras for a stack-key denial: ids only, never key material (S6)."""
    return {"deploy_token_stack_id": getattr(
        api_key, "deploy_token_stack_id", None)}


# back-compat alias (old tests/callers stay green) — the SAME function object.
check_deploy_token_scope = check_stack_key_scope
