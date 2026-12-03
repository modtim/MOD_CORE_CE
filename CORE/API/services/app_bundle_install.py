"""DOROTHY-4 113 [V:1.1.3] - one-call app bundle installer.

POST /v1/apps/{app_id}/install-bundle (routers/apps.py) hands the parsed body
to ``install()``. It folds the old 3-call recipe (check nodes -> upsert each
workflow by slug -> add each to the App's scope) into one idempotent call by
REUSING the by-slug machinery (services/workflow_upsert.py) - no second
workflow writer.

What the bundle does NOT do: it does not REGISTER node definitions. Creating a
node (image admission, Dockerfile builds) needs the ``node:author`` capability
that an app key deliberately lacks (services/app_service_user.py); this call
only VERIFIES that every node kind the bundle names (``nodes`` plus each
workflow's ``required_nodes``) is already available to the tenant and reports
all the missing ones at once.

Authorization is the router's job (principal -> tenant admin, or the App's own
key); the hijack guard for an app key lives here because it needs the
workflow rows: an existing slug must already be in the App's
``allowed_workflow_ids`` (same rule as PUT /v1/road/by-slug/{slug}).

Atomicity: everything that can be checked is checked BEFORE the first write
(slugs, duplicate slugs, node availability, graph size, archived rows, hijack
guard). The writes are then one ``workflow_upsert.upsert`` per workflow; each
commits on its own, so a rare mid-way failure (DB error) leaves the earlier
workflows installed - re-running the same bundle is safe and finishes the job.
"""
from __future__ import annotations

from typing import List, Optional

from sqlalchemy.orm import Session

import schemas
from services import workflow_upsert
from services import workflows_domains_shared_service as _svc


def _hijack_denied(code_reason: str):
    """Same body the by-slug route sends: never says who owns the slug."""
    from utils.http_errors import ApiError
    return ApiError(403, "app_key_scope_denied",
                    "This App's API key is not allowed to write this workflow.")


def authorising_key(db: Session, request, ctx_key):
    """The ApiKey row that authorised the request. The request_principal
    contextvar (``ctx_key``) is not visible from a threadpool sync handler, so
    fall back to the marker the same auth funnel writes (as by-slug does)."""
    if ctx_key is not None:
        return ctx_key
    import models
    kid = getattr(getattr(request, "state", None),
                  "_api_key_policy_enforced_id", None)
    if kid is None:
        return None
    return db.query(models.ApiKey).filter(models.ApiKey.id == int(kid)).first()


def slugs_of(result) -> list:
    return [r.slug for r in result.workflows]


def _all_node_kinds(req: "schemas.AppBundleInstallRequest") -> List[str]:
    seen: dict = {}
    for n in req.nodes:
        seen.setdefault(n, None)
    for wf in req.workflows:
        for n in wf.required_nodes:
            seen.setdefault(n, None)
    return list(seen)


def _check_nodes(db: Session, tenant_id: int, kinds: List[str]) -> None:
    if not kinds:
        return
    res = _svc.validate_required_nodes(db, tenant_id, kinds)
    if not res.get("valid"):
        missing = sorted(res.get("missing_nodes") or [])
        raise workflow_upsert._err(
            422, "Missing %d node(s): %s" % (len(missing), ", ".join(missing)),
            "required_nodes_unavailable")


def _preflight(db: Session, tenant_id: int, req, key_app_id: Optional[int],
               app) -> dict:
    """Validate the whole bundle with zero writes. Returns slug -> existing wf."""
    slugs = [workflow_upsert.validate_slug(w.slug) for w in req.workflows]
    if len(set(slugs)) != len(slugs):
        raise workflow_upsert._err(422, "duplicate slug in bundle",
                                   "bundle_duplicate_slug")
    for w in req.workflows:
        if len(w.required_nodes) > workflow_upsert.MAX_REQUIRED_NODES:
            raise workflow_upsert._err(422, "required_nodes exceeds 50",
                                       "too_many_required_nodes")
        workflow_upsert._graph_size_guard(db, w.graph_json)
    _check_nodes(db, tenant_id, _all_node_kinds(req))
    in_scope = {int(v) for v in (app.allowed_workflow_ids or [])}
    existing: dict = {}
    for slug in slugs:
        wf = workflow_upsert.get_by_slug(db, tenant_id, slug)
        if wf is not None and wf.archived_at is not None:
            raise workflow_upsert._err(409, "workflow is archived",
                                       "workflow_archived")
        if (wf is not None and key_app_id is not None
                and int(wf.id) not in in_scope):
            raise _hijack_denied("workflow_not_in_app_scope")
        existing[slug] = wf
    return existing


def install(db: Session, *, user, tenant_id: int, app,
            req: "schemas.AppBundleInstallRequest",
            key_app_id: Optional[int] = None) -> "schemas.AppBundleInstallResult":
    """Install the bundle into ``app`` (already tenant-checked by the router)."""
    existing = _preflight(db, tenant_id, req, key_app_id, app)
    from services import app_bundle_consent
    consent = app_bundle_consent.build(db, tenant_id=tenant_id, app=app, req=req)
    if not req.dry_run:
        bad = app_bundle_consent.check(req.consent_hash, consent["consent_hash"])
        if bad is not None:
            raise workflow_upsert._err(
                409, (app_bundle_consent.CONSENT_REQUIRED_MSG
                      if bad == app_bundle_consent.CONSENT_REQUIRED_CODE
                      else app_bundle_consent.CONSENT_STALE_MSG), bad)
    kinds = _all_node_kinds(req)
    out = schemas.AppBundleInstallResult(
        app_id=app.id, dry_run=bool(req.dry_run), nodes=kinds,
        consent_hash=consent["consent_hash"],
        consent=(consent if req.dry_run else None))
    in_scope = {int(v) for v in (app.allowed_workflow_ids or [])}
    for w in req.workflows:
        wf = existing[w.slug]
        if req.dry_run:
            new_hash = workflow_upsert.graph_hash(w.graph_json)
            adds_version = (wf is None or
                            workflow_upsert._latest_graph_hash(db, wf) != new_hash)
            out.workflows.append(schemas.AppBundleWorkflowResult(
                slug=w.slug, workflow_id=(wf.id if wf is not None else None),
                would_create=wf is None, would_add_version=adds_version,
                app_scope_added=(wf is None or int(wf.id) not in in_scope)))
            continue
        res = workflow_upsert.upsert(
            db, user=user, tenant_id=tenant_id, slug=w.slug,
            req=schemas.WorkflowUpsertRequest(
                name=w.name, graph_json=w.graph_json,
                required_nodes=list(w.required_nodes),
                description=w.description, add_to_app_id=app.id))
        out.workflows.append(schemas.AppBundleWorkflowResult(
            slug=w.slug, workflow_id=res.workflow_id, version_id=res.version_id,
            created=res.created, version_created=res.version_created,
            app_scope_added=res.app_scope_added))
    out.changed = (not req.dry_run) and any(
        r.created or r.version_created or r.app_scope_added
        for r in out.workflows)
    if req.dry_run:
        out.changed = any(r.would_create or r.would_add_version
                          or r.app_scope_added for r in out.workflows)
    return out
