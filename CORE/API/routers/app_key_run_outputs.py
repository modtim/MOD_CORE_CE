"""BUILD-APPKEY-RUN-ENDPOINTS-1130 [V:1.1.2] — an App reading ITS run outputs.

Two twin routes, each matching ONLY a request that carries an X-API-Key and
NO Authorization header (`services.app_key_scope.AppKeyCredentialRoute` — the
same shape the pre-existing `POST /v1/road/workflow-versions/{id}/run` twin
uses in the road router), mounted in main.py BEFORE the
bearer routers so every bearer caller keeps today's status codes and bodies
byte-for-byte:

  * GET /v1/files/content-by-hash/{content_hash} — a content blob's bytes, for
    an App key ONLY when the blob belongs to an output of a run THIS key
    started (`services.app_key_scope.output_owned_by_key`).
  * GET /v1/assets/{cog_id}/download — an asset's bytes, for an App key ONLY
    when the Cog sits inside the App's `allowed_folder_ids` AND its File row
    belongs to a run THIS key started (`cog_owned_by_key`).

Denials answer the bearer route's OWN 404 (never 403): existence must not leak,
so hash probing, IDOR by cog id, cross-tenant and another App's key all look
identical to an unknown resource. Auth is `require_bearer_or_api_key` (already
ALT_AUTH in tests/test_authz_endpoint_coverage.py), which also runs
`_enforce_api_key_policy` -> `check_app_scope` (403 `app_key_scope_denied` for a
route outside the App's allowlist — unchanged behaviour).

`include_in_schema=False`: the OpenAPI path pin (tests/_openapi_path_pins.py)
count is unchanged by this module.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Dict, List, Optional, Union

from fastapi import (APIRouter, Depends, HTTPException, Query, Request,
                     status)
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

from sqlalchemy.orm import Session

import crud
import models
import schemas
from dependencies import get_db, require_bearer_or_api_key
from utils.minio_client import MinioClient
from services.app_key_scope import (
    AppKeyCredentialRoute as _AppKeyCredentialRoute,
    app_key_row_of_request as _app_key_row_of_request,
    cog_owned_by_key as _cog_owned_by_key,
    output_owned_by_key as _output_owned_by_key,
    user_key_row_of_request as _user_key_row_of_request,
    user_key_run_access_enabled as _user_key_run_access_enabled,
    user_key_scope_allows as _uk_scope_allows,
    user_key_output_owned as _user_key_output_owned,
    user_key_cog_owned as _user_key_cog_owned,
)

logger = logging.getLogger(__name__)

# route_class matches ONLY an X-API-Key request with no Authorization header
# (module docstring contract); without it these twins shadowed the bearer
# routes mounted after them and answered every bearer caller with 401.
router = APIRouter(tags=["App Key - Run Outputs"],
                   route_class=_AppKeyCredentialRoute)


# ---------------------------------------------------------------------------
# GET /v1/road/workflow-versions/{version_id} — the App SEEING a version
# ---------------------------------------------------------------------------
@router.get("/road/workflow-versions/{version_id}", response_model=None, include_in_schema=False)
def get_workflow_version_for_app(
        version_id: int,
        request: Request,
        db: Session = Depends(get_db),
        current_user: models.User = Depends(require_bearer_or_api_key),
):
    """Version metadata for an App key whose App lists the parent workflow.

    Owner decision 11-30: workflow 9 version 8 must be visible AND startable
    when workflow 9 is in the App's `allowed_workflow_ids`. The tenant-scoped
    lookup + that list are the whole rule, and the sealed-workflow graph gate
    (`services.sealed_workflow.require_graph_readable`, unchanged) still runs, so
    a sealed pipeline's graph is never shipped to an App that is not an exempt
    reader - the same verdict the bearer route gives.
    """
    from services import sealed_workflow as _sealed
    from services.app_key_scope import app_key_workflow_allowed as _ak_allowed

    db_version = crud.get_workflow_version_by_id(
        db, version_id=version_id, tenant_id=current_user.tenant_id)
    if db_version is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Workflow version not found")
    parent_workflow = crud.get_workflow_by_id(
        db, workflow_id=db_version.workflow_id, tenant_id=current_user.tenant_id)
    if parent_workflow is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Workflow version not found")
    if not _ak_allowed(db, request, db_version.workflow_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Workflow version not found")
    _sealed.require_graph_readable(db, parent_workflow, current_user)
    resp = schemas.WorkflowVersion.model_validate(db_version)
    if _sealed.is_sealed(db, parent_workflow):
        resp.graph_json = _sealed.expand_for_run(db, db_version)
    return resp


def _stream_object(response):
    """Same bytes pump routers/files.py uses for a storage get_object response."""
    try:
        for chunk in response.stream(8192):
            if chunk:
                yield chunk
    finally:
        try:
            response.close()
        except Exception:
            pass
        try:  # F-11: hand the pooled connection back (routers/files.py does)
            response.release_conn()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# GET /v1/files/content-by-hash/{content_hash}
# ---------------------------------------------------------------------------
@router.get("/files/content-by-hash/{content_hash}", response_model=None, include_in_schema=False)
async def get_content_by_hash_for_app(
        content_hash: str,
        request: Request,
        db: Session = Depends(get_db),
        current_user: models.User = Depends(require_bearer_or_api_key),
):
    """Stream a tenant ContentBlob's bytes for an App key that owns the output.

    Same hex validation, tenant-scoped blob lookup and 404 "Content not found"
    posture as routers/files.py's bearer route. For an App key the per-key rule
    REPLACES the per-user file ACL: the blob must be an output of a run this
    key started, so a blob another run wrote looks exactly like an unknown one.
    """
    from crud.files import get_content_blob

    if not re.fullmatch(r"[0-9a-f]{32,128}", content_hash or ""):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="content_hash must be lowercase hex, 32-128 chars")

    blob = get_content_blob(db, content_hash=content_hash,
                            tenant_id=current_user.tenant_id)
    if not blob:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Content not found")

    sp = blob.storage_path or content_hash
    storage_scheme = os.getenv("STORAGE_SCHEME", "s3")
    if sp.startswith((f"{storage_scheme}://", "s3://", "minio://")):
        after = sp.split("://", 1)[1]
        object_path = "/".join(after.split("/")[1:]) if "/" in after else after
    else:
        object_path = sp

    api_key = _app_key_row_of_request(db, request)
    if api_key is not None:
        _owned = _output_owned_by_key(db, api_key, current_user.tenant_id, object_path)
    else:
        # 12-09 (RTL.7c): a plain USER key reads the outputs of runs it (or its user) started.
        _uk = _user_key_row_of_request(db, request)
        _owned = (_uk is not None and _user_key_run_access_enabled(db)
                  and _uk_scope_allows(_uk, "COG", "view")
                  and _user_key_output_owned(db, _uk, current_user.tenant_id, object_path))
    if not _owned:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Content not found")

    client = MinioClient(tenant_id=current_user.tenant_id)
    try:
        response = client.client.get_object(client.bucket_name, object_path)
    except Exception as e:  # noqa: BLE001 — same 500 shape as the bearer route
        logger.error("app-key content-by-hash stream failed (%s): %s",
                     content_hash, e)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail="Error streaming file")

    mime_type = blob.mime_type or "application/octet-stream"
    ext = (blob.file_extension or "").lower()
    headers = {"X-Content-Type-Options": "nosniff"}
    safe_name = content_hash + (f".{ext}" if ext else "")
    mime_lower = mime_type.lower()
    inline = (mime_lower.startswith("image/") or mime_lower.startswith("text/")
              or mime_lower == "application/pdf")
    headers["Content-Disposition"] = (
        f'{"inline" if inline else "attachment"}; filename="{safe_name}"')
    if blob.size_bytes:
        headers["Content-Length"] = str(blob.size_bytes)
    return StreamingResponse(_stream_object(response),
                             media_type=mime_type, headers=headers)


# ---------------------------------------------------------------------------
# GET /v1/assets/{cog_id}/download
# ---------------------------------------------------------------------------
@router.get("/assets/{cog_id}/download", response_model=None, include_in_schema=False)
async def download_asset_for_app(
        cog_id: int,
        request: Request,
        use_presigned: bool = Query(False),
        db: Session = Depends(get_db),
        current_user: models.User = Depends(require_bearer_or_api_key),
):
    """Hand an App key an asset's bytes when the asset is one of ITS run outputs.

    The Cog must (a) sit inside the App's `allowed_folder_ids` (the funnel's
    `cog` kind, re-checked here from the row so a path param cannot name a
    foreign Cog) and (b) belong to a run THIS key started
    (`services.app_key_scope.cog_owned_by_key`). Then the SAME service the
    bearer route calls delivers the bytes (watermark + marking headers included)
    — no second delivery path.
    """
    from crud.cog_cud import get_cog_by_id_and_tenant
    from services.cogs_assets_cogs_files_service import download_file
    from services.app_key_scope import (
        _cog_in_allowed_folders, _as_id_list)

    cog = get_cog_by_id_and_tenant(db, cog_id=cog_id,
                                   tenant_id=current_user.tenant_id)
    if cog is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="File not found")
    api_key = _app_key_row_of_request(db, request)
    if api_key is None:
        # 12-09 (RTL.7c): a plain USER key reads the assets that are outputs of runs it (or its
        # user) started (no App folder list to check: the run ownership is the whole rule).
        _uk = _user_key_row_of_request(db, request)
        if not (_uk is not None and _user_key_run_access_enabled(db)
                and _uk_scope_allows(_uk, "COG", "view")
                and _user_key_cog_owned(db, _uk, current_user.tenant_id, cog_id)):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                detail="File not found")
    else:
        # r5-lock-ok: the App row is read once to re-check allowed_folder_ids from the row, same read app_key_scope makes
        app = (db.query(models.App)
               .filter(models.App.id == api_key.app_id).first())
        folders = _as_id_list(getattr(app, "allowed_folder_ids", None)) \
            if app is not None else []
        if not _cog_in_allowed_folders(db, cog_id, folders,
                                       current_user.tenant_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                detail="File not found")
        if not _cog_owned_by_key(db, api_key, current_user.tenant_id, cog_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                detail="File not found")

    client = MinioClient(tenant_id=current_user.tenant_id)
    result = download_file(
        db, cog_id=cog_id, use_presigned=use_presigned,
        current_user=current_user, minio_client=client,
        http_request=request)
    if result.get("watermarked"):
        return StreamingResponse(
            [result["content"]],
            media_type=result.get("content_type") or "application/octet-stream",
            headers={"Content-Disposition":
                     f'attachment; filename="{result["filename"]}"'})
    return JSONResponse(content=result)


# ---------------------------------------------------------------------------
# POST /v1/apps/files/access-check — BUILD-DOROTHY1-BULK-ACCESS-CHECK-113
# [V:1.1.3]: an App asks "which of these cog/file ids may THIS end user read?"
# ---------------------------------------------------------------------------
_ACCESS_CHECK_MAX_IDS = 500
_ACCESS_CHECK_RATE_PER_MIN = 60
_ACCESS_CHECK_AUDIT_EVENT = "app_files_access_check"
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


class AppFilesAccessCheckRequest(BaseModel):
    ids: List[Union[int, str]] = Field(..., min_length=1,
                                        max_length=_ACCESS_CHECK_MAX_IDS)


class AppFilesAccessCheckResponse(BaseModel):
    readable: List[Union[int, str]]
    denied_count: int
    unknown_count: int


def _classify_access_id(raw):
    """('file', uuid-str) | ('cog', int) | None (malformed => counted unknown)."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return ("cog", raw) if 0 < raw < 2**31 else None
    s = str(raw).strip()
    if _UUID_RE.match(s):
        return ("file", s.lower())
    # F-15: ASCII digits only ('\u00b2'.isdigit() is True but int() raises)
    if re.fullmatch(r"[0-9]{1,9}", s) and int(s) > 0:
        return ("cog", int(s))
    return None


def _access_check_audit(db, *, tenant_id, user_id, api_key_id, app_id, counts):
    try:
        db.add(models.AuditEvent(
            tenant_id=tenant_id, user_id=user_id,
            event_name=_ACCESS_CHECK_AUDIT_EVENT,
            details={"app_id": app_id, "api_key_id": api_key_id, **counts}))
        db.commit()
    except Exception:  # audit failure must not change the verdict
        try:
            db.rollback()
        except Exception:
            pass
        logger.warning("app files access-check audit write failed app=%s", app_id)


def app_files_access_check(
        body: AppFilesAccessCheckRequest,
        request: Request,
        db: Session = Depends(get_db),
        current_user: models.User = Depends(require_bearer_or_api_key),
):
    """The subset of `ids` the verified end user may READ (same answer as the
    user opening each file). App key + signed X-Mod-Assertion both required;
    never reveals why an id was refused or anything about it."""
    from services import app_forward_auth
    import permissions
    from utils import request_principal
    from utils.rate_limiter import check_rate_limit
    from services.app_key_scope import (_as_id_list, _cog_in_allowed_folders)

    api_key = _app_key_row_of_request(db, request)
    if api_key is None:
        # bearer session or a non-app key: this surface is for Apps only.
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="app_key_required")
    # r5-lock-ok: read-only App row (tenant pin), same read app_key_scope makes
    app = (db.query(models.App)
           .filter(models.App.id == api_key.app_id).first())
    if app is None or app.deleted_at is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="app_key_required")
    tenant_id = int(app.tenant_id)
    app_id = int(app.id)
    key_id = int(api_key.id)
    # F-16 (12-01): an App that DECLARED folder scope gets folder-scoped answers
    # here — an id outside its allowed_folder_ids answers the same `unknown` a
    # nonexistent id does, so the denied/unknown split can no longer sweep the
    # tenant's id space. An App with no allowlist declared nothing to narrow,
    # so its tenant-wide answer is unchanged.
    folders = _as_id_list(getattr(app, "allowed_folder_ids", None))
    scoped = bool(folders)

    check_rate_limit(f"app_files_access_check:{key_id}",
                     _ACCESS_CHECK_RATE_PER_MIN, 60)

    # Platform-verified end-user identity ONLY: the signed assertion. The
    # user id is a CLAIM of a verified token, never a caller-supplied field.
    token = request.headers.get(app_forward_auth.ASSERTION_HEADER)
    try:
        claims = app_forward_auth.verify_app_assertion(
            token, app_id=app_id, tenant_id=tenant_id, db=db,
            check_replay=False)
    except app_forward_auth.AppAssertionError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="assertion_invalid")
    try:
        user_id = int(claims.get("mod_user_id"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="assertion_invalid")
    # r5-lock-ok: read-only end-user row; must be live, active, same tenant
    user = (db.query(models.User)
            .filter(models.User.id == user_id,
                    models.User.tenant_id == tenant_id,
                    models.User.deleted_at.is_(None)).first())
    if user is None or user.status != models.UserStatus.ACTIVE:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="assertion_invalid")

    readable, denied, unknown, seen = [], 0, 0, set()
    # The user's own answer: drop the app key from the request context so the
    # key's scope cannot narrow (or widen) what this PERSON may read.
    tok = request_principal.set_api_key(None)
    try:
        for raw in body.ids:
            dedupe = str(raw).strip().lower()
            if dedupe in seen:
                continue
            seen.add(dedupe)
            kind = _classify_access_id(raw)
            if kind is None:
                unknown += 1
                continue
            what, ident = kind
            if scoped:
                # F-16: outside the App's folders the answer is `unknown`
                # (identical to a nonexistent id) — never `denied`.
                if what == "cog":
                    in_scope = _cog_in_allowed_folders(db, ident, folders,
                                                       tenant_id)
                else:
                    # F-16: the file's PARENT folder carries the same pin.
                    # r5-lock-ok: read-only tenant-pinned parent-cog read of an
                    # already-verified file row (ids only, never names)
                    prow = (db.query(models.File.cog_id)  # r5-lock-ok: read-only
                            # tenant-pinned parent-cog read of a verified file row
                            .filter(models.File.id == ident,
                                    models.File.tenant_id == tenant_id,
                                    models.File.deleted_at.is_(None)).first())
                    in_scope = (prow is not None
                                and _cog_in_allowed_folders(
                                    db, prow[0], folders, tenant_id))
                if not in_scope:
                    unknown += 1
                    continue
            if what == "cog":
                # r5-lock-ok: read-only existence + tenant pin of the id before the permission check
                row = (db.query(models.Cog.id)
                       .filter(models.Cog.id == ident,
                               models.Cog.tenant_id == tenant_id,
                               models.Cog.deleted_at.is_(None)).first())
                ok = row is not None and permissions.can_user_view_cog(
                    db, user_id, ident)
            else:
                # r5-lock-ok: read-only existence + tenant pin of the id before the permission check
                row = (db.query(models.File.id)
                       .filter(models.File.id == ident,
                               models.File.tenant_id == tenant_id,
                               models.File.deleted_at.is_(None)).first())
                ok = row is not None and permissions.can_user_access_file(
                    db, user_id, ident, "view")
            if row is None:
                unknown += 1
            elif ok:
                readable.append(raw)
            else:
                denied += 1
    finally:
        request_principal.reset_api_key(tok)

    _access_check_audit(
        db, tenant_id=tenant_id, user_id=user_id, api_key_id=key_id,
        app_id=app_id,
        counts={"requested": len(seen), "readable": len(readable),
                "denied": denied, "unknown": unknown})
    return AppFilesAccessCheckResponse(
        readable=readable, denied_count=denied, unknown_count=unknown)


# ---------------------------------------------------------------------------
# POST /v1/apps/files/effective-access — BUILD-DOROTHY2-EFFECTIVE-ACCESS-113
# [V:1.1.3]: the FLATTENED answer, in both directions, so an App can filter
# its own search index. Same trust, same helpers and same denial posture as
# the access-check route above; the verdicts stay the production resolvers'.
# ---------------------------------------------------------------------------
_EFF_ACCESS_MAX_IDS = 50          # reverse: ids per call (each is a grant scan)
_EFF_ACCESS_MAX_USERS = 100       # user ids named per reverse entry
_EFF_ACCESS_MAX_PAGE = 200        # forward: files per page
_EFF_ACCESS_RATE_PER_MIN = 30
_EFF_ACCESS_AUDIT_EVENT = "app_files_effective_access"


class AppEffectiveAccessRequest(BaseModel):
    mode: str = Field(..., pattern=r"^(reverse|forward)$")
    ids: Optional[List[Union[int, str]]] = Field(
        default=None, max_length=_EFF_ACCESS_MAX_IDS)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=_EFF_ACCESS_MAX_PAGE, ge=1,
                       le=_EFF_ACCESS_MAX_PAGE)


class AppEffectiveAccessEntry(BaseModel):
    user_ids: List[int]
    team_ids: List[int]
    role_ids: List[int]
    keycloak_group_ids: List[str]
    truncated: bool


class AppEffectiveAccessResponse(BaseModel):
    mode: str
    reverse: Optional[Dict[str, AppEffectiveAccessEntry]] = None
    files: Optional[List[str]] = None
    next_offset: Optional[int] = None
    truncated: bool = False


def _effective_access_audit(db, *, tenant_id, user_id, api_key_id, app_id,
                            counts):
    try:
        db.add(models.AuditEvent(
            tenant_id=tenant_id, user_id=user_id,
            event_name=_EFF_ACCESS_AUDIT_EVENT,
            details={"app_id": app_id, "api_key_id": api_key_id, **counts}))
        db.commit()
    except Exception:  # audit failure must not change the verdict
        try:
            db.rollback()
        except Exception:
            pass
        logger.warning("app files effective-access audit write failed app=%s",
                       app_id)


def app_files_effective_access(
        body: AppEffectiveAccessRequest,
        request: Request,
        db: Session = Depends(get_db),
        current_user: models.User = Depends(require_bearer_or_api_key),
):
    """The flattened effective-access view for an App.

    `mode=reverse`: for each cog/file id, the user/team/role/Keycloak-group
    that may READ it (grantees only, never names; Keycloak groups are reported
    as groups because group membership has no local table). `mode=forward`:
    the file ids the verified end user may READ, one bounded page at a time
    (`next_offset` to continue, `truncated` when a scan bound stopped the walk
    — never a claim that there is nothing more).

    Same trust as access-check: the app key plus the END USER's signed
    X-Mod-Assertion; the user id is a CLAIM of a verified token, never a
    request field. Ids outside the App's tenant, soft-deleted, malformed and
    nonexistent all answer `unknown` (identical), so existence never leaks.
    """
    from services import app_forward_auth
    import permissions
    from utils import request_principal
    from utils.rate_limiter import check_rate_limit
    from services.app_key_scope import (_as_id_list, _cog_in_allowed_folders)

    api_key = _app_key_row_of_request(db, request)
    if api_key is None:
        # bearer session or a non-app key: this surface is for Apps only.
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="app_key_required")
    # r5-lock-ok: read-only App row (tenant pin), same read app_key_scope makes
    app = (db.query(models.App)
           .filter(models.App.id == api_key.app_id).first())
    if app is None or app.deleted_at is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="app_key_required")
    tenant_id = int(app.tenant_id)
    app_id = int(app.id)
    key_id = int(api_key.id)

    check_rate_limit(f"app_files_effective_access:{key_id}",
                     _EFF_ACCESS_RATE_PER_MIN, 60)

    token = request.headers.get(app_forward_auth.ASSERTION_HEADER)
    try:
        claims = app_forward_auth.verify_app_assertion(
            token, app_id=app_id, tenant_id=tenant_id, db=db,
            check_replay=False)
    except app_forward_auth.AppAssertionError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="assertion_invalid")
    try:
        user_id = int(claims.get("mod_user_id"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="assertion_invalid")
    # r5-lock-ok: read-only end-user row; must be live, active, same tenant
    user = (db.query(models.User)
            .filter(models.User.id == user_id,
                    models.User.tenant_id == tenant_id,
                    models.User.deleted_at.is_(None)).first())
    if user is None or user.status != models.UserStatus.ACTIVE:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="assertion_invalid")

    # F-5 (12-01): the effective-access view is folder-scoped like every other
    # App file surface — an App that declared allowed_folder_ids only ever sees
    # (and is only ever asked about) its own folders and their descendants. An
    # id outside them answers the same `unknown` a nonexistent id does, and the
    # forward page never leaves the scope. An App that declared none keeps its
    # tenant-wide answer (nothing was scoped for it).
    folders = _as_id_list(getattr(app, "allowed_folder_ids", None))
    scoped = bool(folders)

    mode = body.mode
    resp = AppEffectiveAccessResponse(mode=mode)
    counts = {"mode": mode}

    # The user's own answer: drop the app key from the request context so the
    # key's scope cannot narrow (or widen) what this PERSON may read.
    tok = request_principal.set_api_key(None)
    try:
        if mode == "reverse":
            reverse: Dict[str, AppEffectiveAccessEntry] = {}
            unknown = 0
            seen = set()
            for raw in (body.ids or []):
                dedupe = str(raw).strip().lower()
                if dedupe in seen:
                    continue
                seen.add(dedupe)
                kind = _classify_access_id(raw)
                if kind is None:
                    unknown += 1
                    continue
                what, ident = kind
                if scoped:
                    # F-5: outside the App's folders the entry is `unknown`
                    # (identical to a nonexistent id) — the reverse view can
                    # no longer name readers of a cog the App was never given.
                    if what == "cog":
                        in_scope = _cog_in_allowed_folders(db, ident, folders,
                                                           tenant_id)
                    else:
                        # F-5: the file's PARENT folder carries the same pin.
                        # r5-lock-ok: read-only tenant-pinned parent-cog read of an
                        # already-verified file row (ids only, never names)
                        prow = (db.query(models.File.cog_id)  # r5-lock-ok: read-only
                                # tenant-pinned parent-cog read of a verified file row
                                .filter(models.File.id == ident,
                                        models.File.tenant_id == tenant_id,
                                        models.File.deleted_at.is_(None)).first())
                        in_scope = (prow is not None
                                    and _cog_in_allowed_folders(
                                        db, prow[0], folders, tenant_id))
                    if not in_scope:
                        unknown += 1
                        continue
                if what == "cog":
                    # r5-lock-ok: read-only existence + tenant pin before the lookup
                    row = (db.query(models.Cog.id)
                           .filter(models.Cog.id == ident,
                                   models.Cog.tenant_id == tenant_id,
                                   models.Cog.deleted_at.is_(None)).first())
                    if row is None:
                        unknown += 1
                        continue
                    uid_list, tid_list, rid_list, gid_list, trunc = (
                        permissions.effective_readers_for_cog(
                            db, ident, max_users=_EFF_ACCESS_MAX_USERS,
                            tenant_id=tenant_id))
                else:
                    # r5-lock-ok: read-only existence + tenant pin before the lookup
                    row = (db.query(models.File.id)
                           .filter(models.File.id == ident,
                                   models.File.tenant_id == tenant_id,
                                   models.File.deleted_at.is_(None)).first())
                    if row is None:
                        unknown += 1
                        continue
                    uid_list, tid_list, rid_list, gid_list, trunc, _anchor = (
                        permissions.effective_readers_for_file(
                            db, ident, max_users=_EFF_ACCESS_MAX_USERS,
                            tenant_id=tenant_id))
                # Grantees are reported only for live, active, same-tenant people.
                # r5-lock-ok: read-only grantee narrowing of an already-resolved
                # candidate set (ids only, never names), same read shape as above
                live = (db.query(models.User.id)  # r5-lock-ok: grantee narrowing
                        .filter(models.User.id.in_(uid_list or {-1}),
                                models.User.tenant_id == tenant_id,
                                models.User.deleted_at.is_(None),
                                models.User.status == models.UserStatus.ACTIVE)
                        .all()) if uid_list else []
                reverse[str(raw)] = AppEffectiveAccessEntry(
                    user_ids=sorted({r[0] for r in live}), team_ids=tid_list,
                    role_ids=rid_list, keycloak_group_ids=gid_list,
                    truncated=trunc)
            resp.reverse = reverse
            counts.update({"requested": len(seen), "resolved": len(reverse),
                           "unknown": unknown})
        else:
            page, next_offset, trunc = permissions.effective_readable_files(
                db, user_id, offset=body.offset,
                limit=min(body.limit or _EFF_ACCESS_MAX_PAGE,
                          _EFF_ACCESS_MAX_PAGE),
                folder_scope=(frozenset(folders) if scoped else None))
            resp.files = page
            resp.next_offset = next_offset
            resp.truncated = trunc
            counts.update({"offset": body.offset, "returned": len(page),
                           "truncated": bool(trunc)})
    finally:
        request_principal.reset_api_key(tok)

    _effective_access_audit(
        db, tenant_id=tenant_id, user_id=user_id, api_key_id=key_id,
        app_id=app_id, counts=counts)
    return resp


# ---------------------------------------------------------------------------
# BUILD-DOROTHY-PULL-PATH-AND-PAYLOAD-DOC-113 [V:1.1.3] — the PULL half of
# Dorothy's ask: after `POST /v1/apps/files/access-check` says WHICH ids the
# end user may read, an App needs a route that LISTS the files inside the App's
# `allowed_folder_ids` and one that hands back a file's BYTES. Two routes:
#
#   GET /v1/apps/files/list            — the readable files in the App's own
#                                        folders (bounded page + `next_offset`)
#   GET /v1/apps/files/{cog_id}/content — one file's bytes (stream, or a
#                                        presigned URL with ?use_presigned=true)
#
# Scope: the funnel pins the download route with the allowlist's own `cog`
# resource kind (the id must be an allowed folder or a descendant of one,
# depth-bounded), and the handler re-checks that pin from the ROW so a path
# param cannot name a foreign Cog — the same two-step the pre-existing
# `GET /v1/assets/{cog_id}/download` app-key twin uses. The listing has no id
# in its path, so its pin lives in the handler: it walks ONLY the App's
# `allowed_folder_ids` downward and never returns anything outside them.
#
# Trust is unchanged from the two access routes above: the app key PLUS the
# END USER's signed X-Mod-Assertion; the verdict is that PERSON's (the key is
# dropped from the request context while the checks run), so an App can never
# read a file its end user could not open, and can never write anything: both
# routes are reads only.
#
# Marking/ITAR posture: the content route delivers through the SAME service
# the user's own download route calls (`services.cogs_assets_cogs_files_service
# .download_file`), so every marking, quarantine, watermark and egress rule
# that route applies is inherited rather than re-implemented — exactly how the
# existing app-key run-output twin behaves. Neither route adds a marking rule
# of its own.
# ---------------------------------------------------------------------------
_LIST_MAX_PAGE = 200            # page-size bound; `next_offset` pages through
_LIST_MAX_WALK = 2000           # rows examined per call (truncated flag, not a cap)
_LIST_MAX_LEVEL_ROWS = 500      # child rows fetched per level query (bounded)
_LIST_MAX_LEVEL_WINDOWS = 8     # level queries per level (bounded level scan)
_LIST_RATE_PER_MIN = 30
_LIST_AUDIT_EVENT = "app_files_list"
_CONTENT_RATE_PER_MIN = 60
_CONTENT_AUDIT_EVENT = "app_files_content"


class AppFilesListRequest(BaseModel):
    folder_id: Optional[int] = Field(default=None, ge=1)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=_LIST_MAX_PAGE, ge=1, le=_LIST_MAX_PAGE)
    include_folders: bool = False


class AppFilesListEntry(BaseModel):
    cog_id: int
    name: str
    cog_type: str
    size_bytes: Optional[int] = None
    mime_type: Optional[str] = None
    file_extension: Optional[str] = None
    content_path: str
    # 12-01.DOROTHY-INDEXING-FOLLOWUPS-113 ask 1 — change detection. `size_bytes`
    # alone cannot tell a same-size edit from an unchanged file, so each entry
    # ALSO carries when the content last changed and the content hash the
    # production download service signs against (the ContentBlob id, i.e. the
    # SHA256 the object key / ETag is built from). ADDITIVE fields only: every
    # pre-existing key keeps its name, type and value.
    updated_at: Optional[str] = None
    content_hash: Optional[str] = None


class AppFilesListResponse(BaseModel):
    files: List[AppFilesListEntry]
    next_offset: Optional[int] = None
    truncated: bool = False


def _app_row_of_request(db, request, api_key):
    """The live App row behind this request's app key (tenant pin)."""
    # r5-lock-ok: read-only App row (tenant pin), same read app_key_scope makes
    app = (db.query(models.App)
           .filter(models.App.id == api_key.app_id).first())
    if app is None or app.deleted_at is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="app_key_required")
    return app


def _verified_end_user(db, request, app):
    """The PERSON behind the App's signed assertion (same gate as above)."""
    from services import app_forward_auth

    token = request.headers.get(app_forward_auth.ASSERTION_HEADER)
    try:
        claims = app_forward_auth.verify_app_assertion(
            token, app_id=int(app.id), tenant_id=int(app.tenant_id), db=db,
            check_replay=False)
    except app_forward_auth.AppAssertionError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="assertion_invalid")
    try:
        user_id = int(claims.get("mod_user_id"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="assertion_invalid")
    # r5-lock-ok: read-only end-user row; must be live, active, same tenant
    user = (db.query(models.User)
            .filter(models.User.id == user_id,
                    models.User.tenant_id == int(app.tenant_id),
                    models.User.deleted_at.is_(None)).first())
    if user is None or user.status != models.UserStatus.ACTIVE:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="assertion_invalid")
    return user


def _enforce_end_user_auditor_gate(request, db, user) -> None:
    """F-3: the user routes put an auditor-account gate on data content; an App
    key resolves to a service user, so apply the SAME gate to the verified END
    USER (a non-admin auditor without data_content_granted is refused 403
    AUDITOR_DATA_CONTENT_FORBIDDEN). No-op on CE (no auditor grants)."""
    from dependencies import _enforce_auditor_data_content
    _enforce_auditor_data_content(request, db, user)


def _app_files_audit(db, *, event: str, app, user_id: int, api_key_id: int,
                     counts: dict) -> None:
    try:
        db.add(models.AuditEvent(
            tenant_id=int(app.tenant_id), user_id=user_id,
            event_name=event,
            details={"app_id": int(app.id), "api_key_id": api_key_id,
                     **counts}))
        db.commit()
    except Exception:  # audit failure must not change the verdict
        try:
            db.rollback()
        except Exception:
            pass
        logger.warning("app files audit write failed app=%s", app.id)


def _readable_file_cogs(db, *, app, user_id: int, folder_id: Optional[int],
                        offset: int, limit: int, include_folders: bool):
    """Every live Cog under the App's own folders (or under `folder_id`, which
    must itself be one of them), kept only when the end user may READ it.

    The walk is downward from `allowed_folder_ids` ONLY — a folder the App was
    not given is never entered, so the listing cannot be steered outside the
    App's scope by a query param. Depth-bounded by the same bound the funnel's
    `cog` pin uses, so a pathological tree cannot loop.
    """
    import permissions
    from services.app_key_scope import (_as_id_list, _cog_in_allowed_folders,
                                        _MAX_FOLDER_WALK_DEPTH)

    tenant_id = int(app.tenant_id)
    folders = _as_id_list(getattr(app, "allowed_folder_ids", None))
    if not folders:
        return [], None, False
    if folder_id is not None:
        # A caller-named folder is admitted ONLY when it is inside the App's
        # own scope (same pin as the download route's `cog` kind).
        if not _cog_in_allowed_folders(db, int(folder_id), folders, tenant_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                detail="Folder not found")
        roots = [int(folder_id)]
    else:
        roots = folders
    # F-9/F-10 (12-01): the walk is DETERMINISTIC — level order, `Cog.id`
    # order inside a level — and `pos` is the position in that walk, which is
    # exactly what `offset` means. Rows before the cursor are skipped
    # STRUCTURALLY (no resolver call), so a page never re-walks 2000 rows and
    # rows past a scan bound stay reachable via the cursor. Every level query
    # is LIMITed (F-9: capped per-level query), and every bound that stops the
    # walk sets `truncated` AND leaves a cursor.
    out: List[tuple] = []
    examined, truncated, pos, more_rows = 0, False, 0, False
    frontier = list(roots)
    depth = 0
    seen = set(roots)
    walk_done = False
    while frontier and depth < _MAX_FOLDER_WALK_DEPTH:  # F-10: = content pin depth
        # r5-lock-ok: one bounded child query per level window, tenant-pinned,
        # in `Cog.id` order (deterministic paging).
        level_rows: List[tuple] = []
        fetch_off, level_more = 0, False
        for _win in range(_LIST_MAX_LEVEL_WINDOWS):
            # one LIMITed child query per level window, tenant-pinned, in
            # `Cog.id` order.
            # r5-lock-ok: the App's own folder rows, the same read the walk
            # always makes, now bounded per level
            chunk = (db.query(models.Cog.id, models.Cog.name,  # r5-lock-ok: the App's
                               # own folder rows, tenant-pinned, bounded per level
                               models.Cog.cog_type, models.Cog.parent_id)
                     .filter(models.Cog.parent_id.in_(frontier),
                             models.Cog.tenant_id == tenant_id,
                             models.Cog.deleted_at.is_(None))
                     .order_by(models.Cog.id)
                     .offset(fetch_off).limit(_LIST_MAX_LEVEL_ROWS + 1).all())
            if len(chunk) > _LIST_MAX_LEVEL_ROWS:
                chunk = chunk[:_LIST_MAX_LEVEL_ROWS]
                level_more = True
            level_rows.extend(chunk)
            fetch_off += len(chunk)
            if not level_more:
                break
            if _win == _LIST_MAX_LEVEL_WINDOWS - 1:
                truncated = True      # the level scan hit its window bound
        _folder_types = (models.CogType.MASTER_FOLDER, models.CogType.ASSET_FOLDER,
                        models.CogType.WORKFLOW_FOLDER, models.CogType.WORKFLOW_RUN,
                        models.CogType.WORKFLOW_STEP)
        nxt: List[int] = []
        for cid, name, ctype, _parent in level_rows:
            if cid in seen:
                continue
            seen.add(cid)
            if ctype in _folder_types:
                nxt.append(cid)     # the subtree continues regardless of page
            listable = (ctype == models.CogType.FILE) or include_folders
            if not listable:
                continue            # not part of the cursor stream at all
            if pos < offset:
                pos += 1            # cheap structural skip, no resolver call
                continue
            if examined >= _LIST_MAX_WALK:
                truncated = True    # cursor at `pos` pages past this bound
                walk_done = True
                break
            examined += 1
            if not permissions.can_user_view_cog(db, user_id, cid):
                pos += 1            # a position is consumed even when denied
                continue
            if len(out) >= limit:
                more_rows = True    # this row is the first one NOT returned
                walk_done = True
                break
            out.append((cid, name, ctype.value if ctype else None))
            pos += 1
        frontier = nxt
        depth += 1
        if walk_done or more_rows:
            break
    if frontier and not walk_done and not more_rows:
        truncated = True            # depth bound stopped the walk

    page = out[:limit]
    # F-9: a cursor whenever the walk stopped early — a scan bound (`truncated`
    # / `walk_done`), a full page (`more_rows`) or rows collected but not
    # returned — pointing at the first cursor position the walk did NOT return,
    # so rows past 2000 remain reachable (a truncated answer NEVER dead-ends
    # with next_offset=None).
    # F-9: a truncated answer NEVER dead-ends. The cursor points at the first
    # row the walk did NOT return: rows already collected but not returned
    # come first (so nothing collected is ever skipped), otherwise the walk
    # position `pos` (which advances past denied rows too, so a page of
    # denials still pages forward). A cursor that would not move stays None.
    if len(out) > len(page):
        next_offset = offset + len(page)
    elif walk_done or more_rows or truncated:
        next_offset = pos if pos > offset else None
    else:
        next_offset = None
    return page, next_offset, truncated


def app_files_list(
        request_obj: Request,
        folder_id: Optional[int] = Query(None, ge=1),
        offset: int = Query(0, ge=0),
        limit: int = Query(_LIST_MAX_PAGE, ge=1, le=_LIST_MAX_PAGE),
        include_folders: bool = Query(False),
        db: Session = Depends(get_db),
        current_user: models.User = Depends(require_bearer_or_api_key),
):
    """The files an App's end user may READ inside the App's own folders.

    Answers with the ids, names and byte metadata the Dashboard's file list
    shows, plus the exact path to fetch each file's bytes (`content_path`), so
    one call is enough for an App to build its own index and then pull.
    """
    from utils.rate_limiter import check_rate_limit
    from utils import request_principal

    api_key = _app_key_row_of_request(db, request_obj)
    if api_key is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="app_key_required")
    # F-17: rate limit BEFORE the (CPU-costly) assertion verify
    check_rate_limit(f"app_files_list:{int(api_key.id)}",
                     _LIST_RATE_PER_MIN, 60)
    app = _app_row_of_request(db, request_obj, api_key)
    user = _verified_end_user(db, request_obj, app)
    _enforce_end_user_auditor_gate(request_obj, db, user)

    tok = request_principal.set_api_key(None)
    try:
        page, next_offset, truncated = _readable_file_cogs(
            db, app=app, user_id=int(user.id), folder_id=folder_id,
            offset=offset, limit=limit, include_folders=include_folders)
        entries: List[AppFilesListEntry] = []
        for cid, name, ctype in page:
            if not include_folders and ctype != models.CogType.FILE.value:
                continue
            size, mime, ext, updated_at, content_hash = _content_meta(
                db, cid, int(app.tenant_id))
            entries.append(AppFilesListEntry(
                cog_id=cid, name=name, cog_type=ctype, size_bytes=size,
                mime_type=mime, file_extension=ext,
                content_path=f"/v1/apps/files/{cid}/content",
                updated_at=updated_at, content_hash=content_hash))
    finally:
        request_principal.reset_api_key(tok)

    _app_files_audit(
        db, event=_LIST_AUDIT_EVENT, app=app, user_id=int(user.id),
        api_key_id=int(api_key.id),
        counts={"returned": len(entries), "offset": offset,
                "truncated": bool(truncated)})
    return AppFilesListResponse(files=entries, next_offset=next_offset,
                                truncated=truncated)


def _iso_utc(dt) -> Optional[str]:
    """ISO-8601 with an explicit offset; naive DB values are read as UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        from datetime import timezone as _tz
        dt = dt.replace(tzinfo=_tz.utc)
    return dt.isoformat()


def _content_meta(db, cog_id: int, tenant_id: int):
    """(size_bytes, mime_type, file_extension, updated_at, content_hash) for
    one cog, from the rows the Dashboard's own list attaches (File row, then
    ContentBlob).

    12-01.DOROTHY-INDEXING-FOLLOWUPS-113 ask 1: `updated_at` is when the
    CONTENT last changed (the cog's latest Version row's created_at, falling
    back to the File row's), and `content_hash` is that Version row's
    content_id — the ContentBlob id, i.e. the SHA256 the object key and the
    S3 ETag are built from (models.ContentBlob: "id = SHA256 hash of content").
    Both come from the SAME row so an app can never see a timestamp move with
    the hash frozen, or the reverse. A cog with no Version row falls back to
    its own ContentBlob row (then the File row's created_at).

    The Version/Blob/File lookups are all tenant-pinned so a hash can never
    cross a tenant boundary. Byte metadata (size/mime/extension) keeps the pre-existing
    lookup unchanged — these are ADDITIVE fields only.
    """
    from crud import assets_cogs_files as _acf_crud

    # --- byte metadata: the pre-existing lookup, unchanged (additive only) ---
    blob = _acf_crud.get_content_blob_for_cog(
        db, cog_id=cog_id, tenant_id=tenant_id)
    if blob is not None:
        size, mime, ext = (blob.size_bytes, blob.mime_type,
                           blob.file_extension)
    else:
        # fallback: carries the byte metadata when no blob row exists.
        # r5-lock-ok: the cog's own active File row, tenant-pinned
        row = (db.query(models.File.size_bytes, models.File.mime_type)
               .filter(models.File.cog_id == cog_id,
                       models.File.tenant_id == tenant_id,
                       models.File.deleted_at.is_(None))
               .first())
        size = row[0] if row else None
        mime = row[1] if row else None
        ext = None

    # --- change detection: the cog's latest Version row is the authority for
    # BOTH new fields, so the pair always moves together on an edit. ---
    updated_at = None
    content_hash = None
    # r5-lock-ok: the cog's own latest_version_id, tenant-pinned
    cog_row = (db.query(models.Cog.latest_version_id)
               .filter(models.Cog.id == cog_id,
                       models.Cog.tenant_id == tenant_id)
               .first())
    latest_version_id = cog_row[0] if cog_row else None
    if latest_version_id:
        # r5-lock-ok: one Version row by primary key, tenant-pinned
        ver = (db.query(models.Version.created_at, models.Version.content_id)
               .filter(models.Version.id == latest_version_id,
                       models.Version.tenant_id == tenant_id)
               .first())
        if ver is not None:
            updated_at = _iso_utc(ver[0])
            content_hash = ver[1]
    if content_hash is None and blob is not None:
        # No Version row for this cog: its own ContentBlob row is the content.
        content_hash = blob.id
    if updated_at is None:
        # r5-lock-ok: one bounded File row, tenant-pinned, timestamp only
        _ts = (db.query(models.File.created_at)
               .filter(models.File.cog_id == cog_id,
                       models.File.tenant_id == tenant_id,
                       models.File.deleted_at.is_(None))
               .first())
        updated_at = _iso_utc(_ts[0] if _ts else None)

    # 12-01.QUARANTINE-RELEASE-EVENT-113 (b): a malware-quarantine RELEASE
    # writes no new bytes, so no Version row moves — and an app polling this
    # list would keep seeing the file as it looked before the flag was set.
    # The release stamps the artefact row's bounded
    # custom_metadata['malware_quarantine_history'] (services/files_service.py),
    # so the newest release timestamp joins the max() this field is built from:
    # `updated_at` = the latest of (content change, quarantine release).
    # ADDITIVE only: a cog with no release history answers exactly as before.
    # r5-lock-ok: the cog's own custom_metadata, tenant-pinned, one row
    _rel = (db.query(models.Cog.custom_metadata)
            .filter(models.Cog.id == cog_id,
                    models.Cog.tenant_id == tenant_id)
            .first())
    from services.files_service import newest_quarantine_release
    _released_at = newest_quarantine_release(_rel[0] if _rel else None)
    if _released_at and (updated_at is None or _released_at > updated_at):
        updated_at = _released_at
    return (size, mime, ext, updated_at, content_hash)


def app_files_content(
        cog_id: int,
        request_obj: Request,
        use_presigned: bool = Query(False),
        db: Session = Depends(get_db),
        current_user: models.User = Depends(require_bearer_or_api_key),
):
    """One file's bytes for an App whose folder scope AND end user both allow it.

    Gated by the SAME service the user's own download route calls, so the
    marking/quarantine/watermark/egress rules of that route apply unchanged.
    By default the object's bytes are STREAMED through the API (a presigned
    URL is not reachable from a published app); `?use_presigned=true` returns
    the short-lived URL JSON instead. A file that requires a watermark is
    served watermarked (or refused), never as raw bytes.
    """
    from crud.cog_cud import get_cog_by_id_and_tenant
    from services.app_key_scope import (_cog_in_allowed_folders, _as_id_list)
    from utils.rate_limiter import check_rate_limit
    from utils import request_principal

    api_key = _app_key_row_of_request(db, request_obj)
    if api_key is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="app_key_required")
    # F-17: rate limit BEFORE the (CPU-costly) assertion verify
    check_rate_limit(f"app_files_content:{int(api_key.id)}",
                     _CONTENT_RATE_PER_MIN, 60)
    app = _app_row_of_request(db, request_obj, api_key)
    user = _verified_end_user(db, request_obj, app)
    _enforce_end_user_auditor_gate(request_obj, db, user)

    cog = get_cog_by_id_and_tenant(db, cog_id=cog_id,
                                   tenant_id=int(app.tenant_id))
    if cog is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="File not found")
    folders = _as_id_list(getattr(app, "allowed_folder_ids", None))
    if not _cog_in_allowed_folders(db, cog_id, folders,
                                   int(app.tenant_id)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="File not found")

    tok = request_principal.set_api_key(None)
    try:
        import permissions
        if not permissions.can_user_view_cog(db, int(user.id), cog_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                detail="File not found")
    finally:
        request_principal.reset_api_key(tok)

    # F-2: an outside collaborator whose grant carries `no_download` is refused
    # (403 EXTERNAL_NO_DOWNLOAD) exactly like the user's own download route.
    # Internal users pass; CE has no such module (no-op).
    from utils.paid_import import optional_paid
    _oc = optional_paid("services.outside_collaborators")
    if _oc is not None:
        try:
            _oc.require_can_download(db, user, cog)
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001 — same degrade as the user route
            logger.warning("app files content: no_download gate unreadable")

    # F-1 (BLOCKER): the ITAR / US-person gate (shared helper in the delivery
    # service). Runs for BOTH delivery shapes (stream and presigned) BEFORE any
    # byte or URL is handed out. CE has no markings -> no gate, no audit stamp.
    from services.cogs_assets_cogs_files_service import (
        delivery_marking_headers, download_file, enforce_us_person_delivery)
    enforce_us_person_delivery(db, tenant_id=int(app.tenant_id),
                               user_id=int(user.id), cog_id=cog_id)

    # the module-level MinioClient import (shared with the run-output twin above)
    client = MinioClient(tenant_id=int(app.tenant_id))
    # Default (use_presigned=false) = bytes streamed through the API: every
    # download_file gate still runs (quarantine, marking/watermark, egress,
    # delivery audit) but no presigned URL is minted, because that URL points
    # at the storage endpoint, which a published app cannot reach.
    from services._base import ServiceError
    try:
        result = download_file(
            db, cog_id=cog_id, use_presigned=use_presigned,
            current_user=user, minio_client=client, http_request=request_obj,
            stream_object=not use_presigned)
    except ServiceError as e:
        # same status map as the user's own download route (403 forbidden /
        # watermark refusal, 404, 423 quarantined, 400, 409, 500). An
        # HTTPException from the service (egress cap 402) propagates as is.
        from routers.cogs.assets_cogs_files import _map_acf_service_error
        raise _map_acf_service_error(e)

    _app_files_audit(
        db, event=_CONTENT_AUDIT_EVENT, app=app, user_id=int(user.id),
        api_key_id=int(api_key.id),
        counts={"cog_id": cog_id, "presigned": bool(use_presigned)})

    # F-4/F-18: the SAME marking/stamp header block the user route uses, in all
    # three delivery shapes (stream, watermarked, presigned JSON).
    headers, result = delivery_marking_headers(
        db, tenant_id=int(app.tenant_id), cog_id=cog_id, result=result)
    headers["Cache-Control"] = "private, no-store"  # F-22
    if result.get("watermarked"):
        headers["X-MOD-Watermark-State"] = result.get("watermark_state", "applied")
        headers["X-Content-Type-Options"] = "nosniff"
        headers["Content-Disposition"] = _attachment_disposition(
            result.get("filename"), cog_id)
        _wm_body = result["content"]
        headers["Content-Length"] = str(len(_wm_body))
        return Response(
            content=_wm_body,
            media_type=_safe_content_type(result.get("content_type")),
            headers=headers)
    so = result.get("stream_object")
    if not so:
        # use_presigned=true: the documented short-lived URL JSON.
        return JSONResponse(content=result, headers=headers)

    # F-22: validator from the object ACTUALLY served; honour If-None-Match.
    _etag = so.get("content_id")
    if _etag:
        headers["ETag"] = f'"{_etag}"'
        _inm = request_obj.headers.get("if-none-match", "")
        if _inm and (_inm.strip() == "*" or f'"{_etag}"' in
                     [t.strip().removeprefix("W/") for t in _inm.split(",")]):
            return Response(status_code=304, headers={
                k: headers[k] for k in ("ETag", "Cache-Control")})

    try:
        response = client.client.get_object(so["bucket"], so["object_path"])
    except Exception as e:  # noqa: BLE001 — same 500 shape as the twin routes
        logger.error("app-key files content stream failed (cog %s): %s",
                     cog_id, e)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail="Error streaming file")
    headers["X-Content-Type-Options"] = "nosniff"
    headers["Content-Disposition"] = _attachment_disposition(
        result.get("filename"), cog_id)
    # F-12: Content-Length is what the storage object really holds (its own
    # response header), never the DB size_bytes, so it cannot disagree with
    # the bytes streamed. Absent -> chunked transfer, no length claimed.
    _len = None
    try:
        _len = (getattr(response, "headers", None) or {}).get("Content-Length")
        _len = str(int(_len)) if _len is not None else None
    except (TypeError, ValueError):
        _len = None
    if _len is not None:
        headers["Content-Length"] = _len
    return StreamingResponse(
        _stream_object(response),
        media_type=_safe_content_type(result.get("content_type")),
        headers=headers)


_SAFE_CT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/"
                         r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*$")


def _safe_content_type(raw) -> str:
    """The file's stored mime type if it is a plain type/subtype, else octet-stream."""
    base = str(raw or "").split(";", 1)[0].strip()
    return base if _SAFE_CT_RE.match(base) else "application/octet-stream"


def _attachment_disposition(name, cog_id: int) -> str:
    """`attachment` header with a name that cannot break out of the quoted string.

    The quoted fallback keeps letters, digits, space . _ - [ ] ( ) (so a
    marking prefix such as "[CUI] " survives); any non-ASCII name also gets an
    RFC 6266 `filename*` so it is not flattened to underscores.
    """
    from urllib.parse import quote
    base = "".join(ch for ch in os.path.basename(str(name or ""))
                   if ch >= " " and ch != "\x7f")
    clean = re.sub(r'[^A-Za-z0-9._ \-\[\]()]', "_", base)
    clean = clean.strip(" .") or f"file-{int(cog_id)}"
    out = f'attachment; filename="{clean}"'
    if base and not base.isascii():
        out += f"; filename*=UTF-8''{quote(base, safe='')}"
    return out


# Registered with the PLAIN APIRoute (route_class_override): this module's
# router class only matches X-API-Key-without-Authorization requests, but a
# bearer user token must reach the handler and be refused 403 (not fall
# through to another router's 404/405).
router.add_api_route(
    "/apps/files/access-check", app_files_access_check, methods=["POST"],
    response_model=AppFilesAccessCheckResponse,
    route_class_override=APIRoute,
    summary="Bulk access check for an App (which ids may the end user read)")

router.add_api_route(
    "/apps/files/effective-access", app_files_effective_access,
    methods=["POST"],
    response_model=AppEffectiveAccessResponse,
    route_class_override=APIRoute,
    summary="Flattened effective access for an App (reverse + forward)")

router.add_api_route(
    "/apps/files/list", app_files_list, methods=["GET"],
    response_model=AppFilesListResponse,
    route_class_override=APIRoute,
    summary="List the files an App's end user may read in the App's folders")

router.add_api_route(
    "/apps/files/{cog_id}/content", app_files_content, methods=["GET"],
    response_model=None,
    route_class_override=APIRoute,
    summary="Fetch one file's bytes for an App (folder-scoped, end-user verdict)")


# ---------------------------------------------------------------------------
# GET /v1/apps/directory/users/lookup + /v1/apps/directory/users/{sub}/groups
# BUILD-DIRECTORY-API-113 [V:1.1.3]: an App resolves a user of ITS OWN tenant
# (by Keycloak sub or email) and lists that user's group names. Rules and the
# no-leak contract live in services/app_directory.py; a user of another tenant
# answers the same 404 as an unknown one.
# ---------------------------------------------------------------------------
_DIRECTORY_RATE_PER_MIN = 120
_DIRECTORY_AUDIT_EVENT = "app_directory_read"


class AppDirectoryUser(BaseModel):
    sub: str
    display_name: str
    email: Optional[str] = None  # echoed ONLY when the caller looked up by it


class AppDirectoryGroups(BaseModel):
    sub: str
    groups: List[str]


def _directory_caller(db, request):
    """(api_key_row, app) for an active App key, else 403 app_key_required."""
    from utils.rate_limiter import check_rate_limit

    api_key = _app_key_row_of_request(db, request)
    if api_key is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="app_key_required")
    # r5-lock-ok: read-only App row (tenant pin), same read app_key_scope makes
    app = (db.query(models.App)
           .filter(models.App.id == api_key.app_id).first())
    if app is None or app.deleted_at is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="app_key_required")
    # F-5: the directory is an explicit per-App grant, default OFF.
    from services.app_key_scope import app_capability_enabled
    if not app_capability_enabled(app, "directory_read"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="app_capability_disabled")
    check_rate_limit(f"app_directory:{int(api_key.id)}",
                     _DIRECTORY_RATE_PER_MIN, 60)
    # F-8: and a per-App ceiling across all of the App's keys.
    try:
        from services.platform_settings import get_setting
        per_app = int(get_setting("app_directory.reads_per_minute",
                                  db=db, tenant_id=int(app.tenant_id)) or 0)
    except Exception:  # noqa: BLE001 - a settings hiccup never blocks reads
        per_app = 240
    if per_app > 0:
        check_rate_limit(f"app_directory_app:{int(app.id)}", per_app, 60)
    return api_key, app


def _directory_audit(db, api_key, app, op, found):
    # F-8: audit successful reads only. A miss writes nothing (one audit row +
    # commit per probe was a flood vector); misses are bounded by the rate limits.
    if not found:
        return
    try:
        db.add(models.AuditEvent(
            tenant_id=int(app.tenant_id), user_id=api_key.user_id,
            event_name=_DIRECTORY_AUDIT_EVENT,
            details={"app_id": int(app.id), "api_key_id": int(api_key.id),
                     "op": op, "found": bool(found)}))
        db.commit()
    except Exception:  # audit failure must not change the answer
        try:
            db.rollback()
        except Exception:
            pass
        logger.warning("app directory audit write failed app=%s", app.id)


def _directory_not_found():
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                         detail="user_not_found")


def app_directory_lookup(
        request: Request,
        sub: Optional[str] = Query(None, max_length=64),
        email: Optional[str] = Query(None, max_length=255),
        db: Session = Depends(get_db),
        current_user: models.User = Depends(require_bearer_or_api_key),
):
    """One user of the App's own tenant, by `sub` OR `email` (exactly one)."""
    from services import app_directory
    api_key, app = _directory_caller(db, request)
    if bool(sub) == bool(email):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="exactly_one_of_sub_or_email")
    tid = int(app.tenant_id)
    if sub:
        row = app_directory.find_user_by_sub(db, tid, sub)
    else:
        row = app_directory.find_user_by_email(db, tid, email)
    _directory_audit(db, api_key, app, "lookup_sub" if sub else "lookup_email",
                     row is not None)
    if row is None:
        raise _directory_not_found()
    return AppDirectoryUser(
        sub=row.keycloak_user_id,
        display_name=app_directory.display_name_of(row),
        email=(email.strip() if email else None))


def app_directory_user_groups(
        sub: str,
        request: Request,
        db: Session = Depends(get_db),
        current_user: models.User = Depends(require_bearer_or_api_key),
):
    """Bare Keycloak group names of one user of the App's own tenant."""
    from services import app_directory
    api_key, app = _directory_caller(db, request)
    row = app_directory.find_user_by_sub(db, int(app.tenant_id), sub)
    _directory_audit(db, api_key, app, "groups", row is not None)
    if row is None:
        raise _directory_not_found()
    try:
        names = app_directory.kc_user_group_names(row.keycloak_user_id)
    except app_directory.DirectoryUnavailable:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="directory_unavailable")
    return AppDirectoryGroups(sub=row.keycloak_user_id, groups=names)


router.add_api_route(
    "/apps/directory/users/lookup", app_directory_lookup, methods=["GET"],
    response_model=AppDirectoryUser,
    route_class_override=APIRoute,
    summary="Look up a user of the App's own tenant by sub or email")

router.add_api_route(
    "/apps/directory/users/{sub}/groups", app_directory_user_groups,
    methods=["GET"],
    response_model=AppDirectoryGroups,
    route_class_override=APIRoute,
    summary="List a same-tenant user's group names")
