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

from fastapi import (APIRouter, Depends, HTTPException, Query, Request,
                     status)
from fastapi.responses import JSONResponse, StreamingResponse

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
    if api_key is None or not _output_owned_by_key(
            db, api_key, current_user.tenant_id, object_path):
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
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="File not found")
    # r5-lock-ok: the App row is read once to re-check allowed_folder_ids from the row, same read app_key_scope makes
    app = (db.query(models.App)
           .filter(models.App.id == api_key.app_id).first())
    folders = _as_id_list(getattr(app, "allowed_folder_ids", None)) \
        if app is not None else []
    if not _cog_in_allowed_folders(db, cog_id, folders):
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
