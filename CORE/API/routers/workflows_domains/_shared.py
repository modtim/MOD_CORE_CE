# Auto-generated domain sub-module (Gate 2a split of routers/workflows.py).
# Behavior-preserving: endpoints MOVED verbatim, grouped by audit domain.
from typing import List, Optional, Dict, Any
from fastapi import APIRouter, Depends, status, HTTPException, BackgroundTasks, Body, UploadFile, File
from fastapi.responses import StreamingResponse, JSONResponse
from sqlalchemy.orm import Session
from sqlalchemy import cast, String
import os
import schemas, crud, models
from dependencies import get_db, require_active_and_onboarded_user, get_keycloak_token, require_harbor_credentials, require_workflow_run_key
try:
    from utils.pricing import get_postpaid_credit_price, get_overage_credit_price
except ImportError:
    def get_postpaid_credit_price(*args, **kwargs):
        return 0

    def get_overage_credit_price(*args, **kwargs):
        return 0
from product_names import themed_logger
logger = themed_logger('routers.workflows_domains._shared', 'workflows')
from pydantic import BaseModel
import json
import io
import re
import zipfile
import uuid
import logging
from dependencies import require_bearer_or_api_key
from utils.run_task_auth import node_or_onboarded_user_principal, pin_run_task_tenant

def _user_can_see_timing(db: Session, user: models.User) -> bool:
    """Check if the user's deployment/tenant is entitled to workflow timing.
    Resolves through the central entitlement gate (SaaS Plan, self-host
    license, or Core baseline — which grants timing)."""
    from services import workflows_domains_shared_service as _svc
    return _svc.user_can_see_timing(db, user)

def _user_can_access_workflow(db, current_user, db_workflow, capability: str = "view") -> bool:
    """Per-workflow authorization. Tenant-scoping alone is NOT enough — without
    this, any tenant user could load/edit/delete any workflow in the tenant.

    Access is granted to the workflow's owner or a user/team/role that holds the
    requested capability via the resource-permission system. No platform-admin
    bypass (ISO/DoD tenant isolation): a platform admin needs a real grant in the
    tenant, same as any user.

    BUILD-APPKEY-RUN-ENDPOINTS-1130 [V:1.1.2] adds ONE capability-BOUNDED app-
    key branch: an APP key may access the workflow ONLY for `view` (the App
    seeing the workflow + its versions) and `execute` (starting a run of it) —
    the App's `allowed_workflow_ids` IS that verdict (owner decision 11-30:
    workflow 9 version 8 must be startable when workflow 9 is in the list), and
    the per-user grant cannot express it because an App's backing service user
    holds no grant on the owner's workflow. Every OTHER capability (edit /
    delete / can_process / ...) falls through to the per-user grant below,
    unchanged, so an App can never edit or delete the owner's workflow.

    The key is read from `utils.request_principal.get_app_run_key()` — an
    app-key route twin hands the resolved ApiKey row down EXPLICITLY
    (`set_app_run_key`, reset after the call), because `get_api_key()` is
    invisible from a SYNC route body (FastAPI runs it in a threadpool worker;
    routers/workflows_domains/workflow_by_slug.py:_authorising_key documents the
    same thing). A bearer caller never sets it -> None -> verdict byte-identical
    to today's.
    """
    from services.app_key_scope import (
        app_key_for_handler as _ak_for_handler,
        _as_id_list as _ak_as_id_list,
    )
    # REVIEW-APPKEY-RUN-ENDPOINTS-1130 (R-1): restore the None guard this edit
    # dropped (a missing workflow answered False -> 404, never an AttributeError).
    if db_workflow is None:
        return False
    from resource_permissions import _api_key_scope_allows as _ak_scope_allows
    _ak = _ak_for_handler()
    # (R-3) the App branch honours the key's own read-only / capability_scope
    # limits (a read-only App key must not start runs), same rule authorize() applies.
    if _ak is not None and capability in ("view", "execute") \
            and _ak_scope_allows(_ak, models.ResourceType.WORKFLOW, capability):
        _app = (db.query(models.App)
                .filter(models.App.id == getattr(_ak, "app_id", None)).first())
        _allowed = set(_ak_as_id_list(getattr(_app, "allowed_workflow_ids", None))) \
            if (_app is not None and _app.deleted_at is None
                and _app.status == "active") else set()
        if db_workflow.id is not None and int(db_workflow.id) in _allowed:
            return True
    from resource_permissions import authorize
    return authorize(
        db, current_user, models.ResourceType.WORKFLOW, capability, db_workflow.id
    )

def _run_view_scope(db, current_user):
    """(see_all, ids) — which workflows' RUN history `current_user` may see.

    Mirrors GET /workflows/{id}'s "view" decision via
    resource_permissions.workflow_view_scope, so a user sees run history only for
    workflows they own or hold an active "view" grant/share on — the same gate
    the workflow-list endpoint uses. Tenant-scoping alone is NOT enough: without
    this a standard user could read run metadata (and costs/outputs) for the
    owner's private workflows. Platform admins retain full visibility (the
    system/admin path is preserved).

    see_all=True -> ids is None (every workflow in scope). Otherwise ids is the
    exact set of visible workflow ids (possibly empty).
    """
    if getattr(current_user, "is_platform_admin", False):
        return True, None
    from resource_permissions import workflow_view_scope
    return workflow_view_scope(db, current_user)

def _user_can_view_workflow(db, current_user, workflow_id) -> bool:
    """True if `current_user` may see run history for `workflow_id`."""
    see_all, ids = _run_view_scope(db, current_user)
    return see_all or (workflow_id is not None and workflow_id in (ids or set()))

def _user_can_view_run(db, current_user, db_run) -> bool:
    """True if `current_user` may see `db_run` — its workflow is in their view
    scope (owned/granted), or they are a platform admin.

    BUILD-APPKEY-RUN-ENDPOINTS-1130 [V:1.1.2] adds ONE app-key branch: an APP
    key may see the run when the run's workflow is in the App's
    `allowed_workflow_ids` AND that KEY started the run
    (`services.app_key_scope.run_started_by_key`). The per-user grant cannot
    express this — an App's backing service user holds no grant on the owner's
    workflow, which is why the run panels answered 404 for App 2. The key comes
    from `services.app_key_scope.app_key_for_handler()`: the auth contextvar
    where the handler can see it, else the explicit hand-down an app-key route
    twin makes (`set_app_run_key`, because a SYNC handler FastAPI runs in the
    threadpool cannot see the contextvar — documented at
    routers/workflows_domains/workflow_by_slug.py:_authorising_key). A bearer
    session and a non-app key resolve None, so their verdict is byte-identical
    to today's. Routes that take a bearer-only auth dependency never reach here
    with an app key (they answer 401 first), so the branch is confined to the
    app-key twins + the routes that already accept app keys.
    """
    if db_run is None:
        return False
    from services.app_key_scope import (
        app_key_for_handler as _ak_for_handler,
        run_started_by_key as _run_started_by_key,
        _as_id_list as _ak_as_id_list,
    )
    _ak = _ak_for_handler()
    if _ak is not None:
        if db_run.deleted_at is not None:
            return False
        _app = (db.query(models.App)
                .filter(models.App.id == getattr(_ak, "app_id", None)).first())
        _allowed = set(_ak_as_id_list(getattr(_app, "allowed_workflow_ids", None))) \
            if _app is not None else set()
        if (db_run.workflow_id is not None
                and int(db_run.workflow_id) in _allowed
                and _run_started_by_key(db, _ak, db_run.id)):
            return True
    return _user_can_view_workflow(db, current_user, db_run.workflow_id)

def _user_can_read_run(db, current_user, db_run) -> bool:
    """True if `current_user` may READ a run's status/progress/node-status/logs.

    V112-OWN-RUN-LOGS-1130 (owner Tim 11-30: a person must be able to read their
    OWN run logs for the ability to provide bug reports): the existing view gate
    PLUS the owner rule that a person can always read a run THEY STARTED
    (resource_permissions.is_own_run — the run's triggered_by_user_id is the
    caller, same tenant), even holding no `view` right on the workflow. NOT a
    widening of `_user_can_view_run`: run detail, runs lists, provenance, proof
    bundles, debug and every other surface keep the strict view gate; a run that
    is neither theirs nor viewable stays a 404.
    """
    if db_run is None:
        return False
    if _user_can_view_run(db, current_user, db_run):
        return True
    from resource_permissions import is_own_run
    return is_own_run(db, current_user, db_run)

def _format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)}s"
    elif seconds < 3600:
        return f"{int(seconds / 60)}m {int(seconds % 60)}s"
    else:
        return f"{int(seconds / 3600)}h {int((seconds % 3600) / 60)}m"

_NODE_ACTIONS_PHASE1 = {"skip", "force_fail", "cancel_downstream_now", "cancel_downstream_drain"}

_NODE_ACTIONS_PHASE2 = {"rerun_same_data", "rerun_with_downstream"}

_NODE_ACTIONS_PHASE3 = {"clear_cache"}

_ALL_NODE_ACTIONS = _NODE_ACTIONS_PHASE1 | _NODE_ACTIONS_PHASE2 | _NODE_ACTIONS_PHASE3

def _node_output_rows(db, run, graph_node_id):
    """WorkflowNodeOutput rows produced by graph_node_id in this run."""
    from services import workflows_domains_shared_service as _svc
    return _svc.node_output_rows(db, run, graph_node_id)

_ACTIVE_TASK_STATUSES = (
    models.ApiTaskStatus.PENDING, models.ApiTaskStatus.ASSIGNED,
    models.ApiTaskStatus.CLAIMED, models.ApiTaskStatus.RUNNING,
)

def _clear_node_pause(run, node_id: str) -> bool:
    """Drop a node from the run's pause list. A skip / force-fail / re-run
    RESOLVES a pause point, so the node must leave the yellow paused state
    rather than showing paused + the new state at once. Returns True if a pause
    was actually cleared."""
    from sqlalchemy.orm.attributes import flag_modified
    current = list(run.paused_nodes or [])
    if node_id not in current:
        return False
    run.paused_nodes = [n for n in current if n != node_id]
    flag_modified(run, "paused_nodes")
    return True

def _node_action_audit(db, run, current_user, action: str, node_id: str,
                       prior: str = None, extra: dict = None):
    """Append-only record of one control action (ISO): run timeline + audit log."""
    from services.workflow_orchestrator import _emit_run_event
    meta = {"node_id": node_id, "action": action, "prior_state": prior}
    if extra:
        meta.update(extra)
    try:
        _emit_run_event(db, run.id, "operator", "info",
                        f"node-action '{action}' on {node_id} by user {current_user.id}", meta)
    except Exception:  # noqa: BLE001
        pass
    try:
        db.add(models.AuditEvent(
            tenant_id=current_user.tenant_id, user_id=current_user.id,
            event_name="NODE_RUN_ACTION",
            details={"workflow_run_id": run.id, **meta},
        ))
    except Exception:  # noqa: BLE001
        pass

def _noderun_for(db, run, graph_node_id: str):
    from services import workflows_domains_shared_service as _svc
    return _svc.noderun_for(db, run, graph_node_id)

def _downstream_node_ids(run, node_id: str) -> list:
    """All graph_node_ids strictly downstream of node_id, from the run's plan."""
    plan = (run.parameters or {}).get("execution_plan") or {}
    dependents = plan.get("dependents", {}) or {}
    out, seen, queue = [], set(), list(dependents.get(node_id, []) or [])
    while queue:
        n = queue.pop(0)
        if n in seen:
            continue
        seen.add(n)
        out.append(n)
        queue.extend(dependents.get(n, []) or [])
    return out

_ACTIVE_TASK_STATUSES_CTRL = (
    models.ApiTaskStatus.PENDING, models.ApiTaskStatus.ASSIGNED,
    models.ApiTaskStatus.CLAIMED, models.ApiTaskStatus.RUNNING,
)

METADATA_ROOT = os.getenv("METADATA_ROOT", "/metadata")

def _find_metadata_file(node_kind: str) -> Optional[str]:
    """
    Find the metadata `.py` file for a given node_kind by scanning the metadata directory.

    Searches system/ and tenant_generated/ folders for .py files containing
    a matching node_kind assignment in their METADATA BLOCK.
    """
    search_dirs = [
        os.path.join(METADATA_ROOT, "system"),
        os.path.join(METADATA_ROOT, "tenant_generated"),
    ]

    # Pattern: node_kind = "some_id" or node_kind = 'some_id'
    pattern = re.compile(rf'''node_kind\s*=\s*["']{re.escape(node_kind)}["']''')

    for search_dir in search_dirs:
        if not os.path.isdir(search_dir):
            continue
        for filename in os.listdir(search_dir):
            if not filename.endswith(".py"):
                continue
            filepath = os.path.join(search_dir, filename)
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    # Only read the first 50 lines (metadata block is at the top)
                    head = "".join(f.readline() for _ in range(50))
                if pattern.search(head):
                    return filepath
            except Exception:
                continue
    return None

# F12-WORKFLOW-IMPORT-SHOWS-REAL-ERROR: a failed workflow import must reach the
# user with a SAFE reason instead of a bare framework 500. All four import routes
# (/import, /import-zip, /validate-import, /validate-import-zip) funnel through
# the two helpers below, so the mapping lives here once. Style follows 42d77c5594
# (model_cache_admin): short human sentence, no stack traces, no paths, no secrets.
def _sanitize_import_reason(text, limit: int = 160) -> str:
    """One-line, path-free reason safe to show a user."""
    cleaned = " ".join(str(text).split())
    for marker in ("Traceback", "/app/", 'File "'):
        cleaned = cleaned.replace(marker, "[redacted]")
    return cleaned[:limit]


def _reraise_safe_import_error(exc: Exception, action: str) -> None:
    """Map an exception escaping the shared import path to a safe HTTPException.

    - ValueError / KeyError (the user's file being wrong) -> 422 with the
      sanitized reason built from the exception's own message.
    - anything else -> fixed 500 sentence + a correlation id that is also
      logged (never the raw exception text).
    """
    if isinstance(exc, (ValueError, KeyError)):
        raise HTTPException(
            status_code=422,
            detail=f"invalid workflow: {_sanitize_import_reason(exc)}",
        )
    corr = uuid.uuid4().hex[:12]
    logger.error("%s failed unexpectedly (ref %s): %s: %s",
                 action, corr, type(exc).__name__, exc, exc_info=True)
    raise HTTPException(
        status_code=500,
        detail=f"could not {action}: internal error (ref {corr})",
    )


# VALIDATE-IMPORT-ZIP-REWORK: ONE validation path for BOTH import routes.
# POST /road/import-zip and POST /road/validate-import-zip used to keep separate
# checks, so the Import dialog could say "Ready to Import" for a zip that
# import-zip itself would reject (zip-slip / symlink / zip-bomb entries, a
# non-.zip filename, a non-UTF-8 or non-manifest DAG .py). The rules below are
# pure: they read the uploaded bytes and (for the caps) platform settings, and
# raise the SAME HTTPException (status + detail) on BOTH routes. No writes, no
# side effects, no zip-entry rule weakened.
def _validate_import_zip_entries(zf: zipfile.ZipFile, db: Session) -> None:
    """GSEC R-007 (SEC-6-001): reject a workflow-import ZIP before anything is
    written to disk.

    - Absolute paths, drive letters and `..` traversal in any entry name.
    - Symlink / hardlink entries (external_attr high bits).
    - More than `workflow_import.zip_max_entries` entries.
    - Total uncompressed size over `workflow_import.zip_max_uncompressed_bytes`
      (checked entry-by-entry while reading, so decompression never runs past
      the cap — the zip-bomb guard).

    Raises 422 with a clear detail on any violation.
    """
    from services import platform_settings as _psr_zip
    try:
        max_entries = int(_psr_zip.get_setting("workflow_import.zip_max_entries", db=db))
        max_bytes = int(_psr_zip.get_setting("workflow_import.zip_max_uncompressed_bytes", db=db))
    except Exception as e:  # noqa: BLE001 — settings must not break import
        logger.warning("zip-import cap settings unreadable, using defaults: %s", e)
        max_entries, max_bytes = 500, 64 * 1024 * 1024

    names = zf.namelist()
    if len(names) > max_entries:
        raise HTTPException(
            status_code=422,
            detail=f"ZIP contains {len(names)} entries; maximum allowed is {max_entries}",
        )

    total_uncompressed = 0
    for info in zf.infolist():
        name = info.filename
        # Reject absolute paths and drive-lettered paths
        if name.startswith("/") or name.startswith("\\") or (len(name) >= 2 and name[1] == ":"):
            raise HTTPException(status_code=422, detail=f"ZIP entry {name!r} has an absolute path")
        # Reject `..` traversal in any path segment
        parts = name.replace("\\", "/").split("/")
        if any(part == ".." for part in parts):
            raise HTTPException(status_code=422, detail=f"ZIP entry {name!r} attempts path traversal")
        # Reject symlink and other non-regular special entries (symlink,
        # device, fifo, socket) — a zip may carry these in external_attr.
        file_type = (info.external_attr >> 16) & 0o170000
        if file_type not in (0, 0o100000):  # 0 = mode unset, 0o100000 = regular
            raise HTTPException(
                status_code=422,
                detail=f"ZIP entry {name!r} is not a regular file (mode {oct(file_type)})",
            )
        # Accumulate uncompressed size, reading incrementally so we stop
        # at the cap (a bomb's later entries are never inflated).
        if not name.endswith("/"):
            total_uncompressed += info.file_size
            if total_uncompressed > max_bytes:
                raise HTTPException(
                    status_code=422,
                    detail=f"ZIP uncompressed size exceeds the {max_bytes}-byte limit",
                )


def _validate_import_zip_bundle(filename: Optional[str], contents: bytes,
                                db: Session):
    """Validate an uploaded workflow ZIP bundle. Returns
    ``(manifest, dags)`` where ``dags`` is the ordered list of
    ``(zip_name, metadata_filename, utf8_source)`` for the ``dags/*.py``
    entries the import would install.

    Rejection order and wording are import-zip's (the route that has always
    enforced them), so /validate-import-zip now rejects exactly what
    /import-zip rejects:

    1. filename not ``.zip``            -> 400 "File must be a .zip archive"
    2. not a readable ZIP               -> 400 "Invalid ZIP file"
    3. hostile archive entries          -> 422 (see _validate_import_zip_entries)
    4. no workflow.json                 -> 400 "ZIP must contain workflow.json"
    5. workflow.json is not valid JSON  -> 400 "Invalid workflow.json"
    6. manifest is not a JSON object    -> 400 "invalid workflow.json: expected a JSON object"
    7. manifest has no graph_json       -> 400 "workflow.json missing graph_json"
    8. DAG .py is not UTF-8             -> 422
    9. DAG .py is not a literal metadata manifest -> 422 (RCE gate, GSEC R-007)

    Pure: nothing is written and no DB row is touched.
    """
    if not filename or not filename.endswith(".zip"):
        raise HTTPException(status_code=400, detail="File must be a .zip archive")

    try:
        zf = zipfile.ZipFile(io.BytesIO(contents), "r")
    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail="Invalid ZIP file")

    # GSEC R-007: reject hostile archives (traversal, symlinks, zip bombs)
    # before any file touches disk.
    _validate_import_zip_entries(zf, db)

    # Extract workflow.json
    if "workflow.json" not in zf.namelist():
        raise HTTPException(status_code=400, detail="ZIP must contain workflow.json")

    try:
        manifest = json.loads(zf.read("workflow.json"))
    except (json.JSONDecodeError, KeyError) as e:
        logger.error("Invalid workflow.json: %s", e)
        raise HTTPException(status_code=400, detail="Invalid workflow.json")

    # F12: a workflow.json holding a JSON list/string used to fall through to
    # `manifest.get(...)` and escape as a bare framework 500. This is the user's
    # file being wrong, so it is input validation: 400 with a reason.
    if not isinstance(manifest, dict):
        raise HTTPException(
            status_code=400,
            detail="invalid workflow.json: expected a JSON object",
        )

    if not manifest.get("graph_json"):
        raise HTTPException(status_code=400, detail="workflow.json missing graph_json")

    # Collect the DAG sources the import would install, applying the same
    # name filters the install loop uses, and the GSEC R-007 manifest gate.
    from services.node_scanner import is_literal_metadata_manifest
    dags = []
    for name in zf.namelist():
        if not name.startswith("dags/") or not name.endswith(".py"):
            continue

        metadata_filename = os.path.basename(name)
        if not metadata_filename:
            continue

        # SECURITY: Validate filename — no path traversal
        if ".." in metadata_filename or "/" in metadata_filename:
            continue

        try:
            metadata_content = zf.read(name).decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(
                status_code=422,
                detail=f"python DAG '{metadata_filename}' is not valid UTF-8 text",
            )
        if not is_literal_metadata_manifest(metadata_content):
            raise HTTPException(
                status_code=422,
                detail="python DAG import requires the manifest format "
                       f"(literal assignments only) — file '{metadata_filename}' "
                       "contains non-literal code and was rejected",
            )
        dags.append((name, metadata_filename, metadata_content))

    zf.close()
    return manifest, dags


def _create_imported_workflow(
    db: Session,
    current_user,
    graph_json: dict,
    required_nodes: list,
    new_name: str,
    installed_dags: list = None,
) -> schemas.WorkflowImportResult:
    """Shared logic for creating an imported workflow."""
    from services import workflows_domains_shared_service as _svc
    try:
        return _svc.create_imported_workflow(
            db, current_user, graph_json, required_nodes, new_name, installed_dags,
        )
    except HTTPException:
        raise
    except Exception as e:
        _reraise_safe_import_error(e, "import workflow")

def _validate_required_nodes(db: Session, tenant_id: int, required_nodes_list: list) -> dict:
    """Shared validation logic for checking node availability."""
    from services import workflows_domains_shared_service as _svc
    try:
        return _svc.validate_required_nodes(db, tenant_id, required_nodes_list)
    except HTTPException:
        raise
    except Exception as e:
        _reraise_safe_import_error(e, "validate imported nodes")

__all__ = [
    '_user_can_see_timing',
    '_user_can_access_workflow',
    '_run_view_scope',
    '_user_can_view_workflow',
    '_user_can_view_run',
    '_user_can_read_run',
    '_format_duration',
    '_node_output_rows',
    '_clear_node_pause',
    '_node_action_audit',
    '_noderun_for',
    '_downstream_node_ids',
    '_find_metadata_file',
    '_create_imported_workflow',
    '_validate_required_nodes',
    '_validate_import_zip_entries',
    '_validate_import_zip_bundle',
    '_NODE_ACTIONS_PHASE1',
    '_NODE_ACTIONS_PHASE2',
    '_NODE_ACTIONS_PHASE3',
    '_ALL_NODE_ACTIONS',
    '_ACTIVE_TASK_STATUSES',
    '_ACTIVE_TASK_STATUSES_CTRL',
    'METADATA_ROOT',
]
