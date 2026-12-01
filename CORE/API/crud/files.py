"""Query layer for the Files upload domain (Gate 2b, routers/files.py).

The ONLY place `db.query(models.Cog)` / `db.query(models.ContentBlob)` lives
for the `/upload` endpoint. Business policy (folder-permission 404-vs-403,
storage-limit enforcement, dedupe-vs-create decisions) lives in
`services/files_service.py`; upload/streaming mechanics stay in
`routers/files.py` per the Gate 2b partial-migration allowance for
upload/download handlers.
"""
from typing import Optional

from sqlalchemy.orm import Session

import models


def get_active_folder(db: Session, cog_id: int, tenant_id: int) -> Optional[models.Cog]:
    """Fetch a non-deleted Cog (folder) by id, scoped to `tenant_id`.

    Returns None if absent, soft-deleted, or owned by another tenant — the
    service maps None to a 404 (never leaking cross-tenant existence).
    """
    return db.query(models.Cog).filter(
        models.Cog.id == cog_id,
        models.Cog.tenant_id == tenant_id,
        models.Cog.deleted_at.is_(None)
    ).first()


def get_content_blob(db: Session, content_hash: str, tenant_id: int) -> Optional[models.ContentBlob]:
    """Fetch a ContentBlob by its content hash, scoped to `tenant_id`.

    ContentBlob has no `deleted_at` (it predates SoftDeleteMixin and is not in
    database.py's soft-delete listener) -- filters ported 1:1 from the
    original inline query, unchanged.
    """
    return db.query(models.ContentBlob).filter(
        models.ContentBlob.id == content_hash,
        models.ContentBlob.tenant_id == tenant_id
    ).first()


# FIX-LINT-R5-FILES-1128: the four raw db.query() sites the strict lint (rule
# R5) flags in routers/files.py are the FIX-FILE-CONTENT-ACL (11-26) content
# gates. They are read-only lookups, so they move here verbatim (same filters,
# same order, same rows); the ACL decision itself stays in the router helpers.

def get_run_ids_for_file(db: Session, file_id: int) -> list:
    """WorkflowRun ids that carry `file_id` as a run file (not soft-deleted).

    Ported 1:1 from the inline query in routers/files.py::_file_bytes_allowed;
    returns the run ids (was a list of 1-tuples) in the same row order.
    """
    return [r[0] for r in db.query(
        models.WorkflowRunFile.workflow_run_id
    ).filter(
        models.WorkflowRunFile.file_id == file_id,
        models.WorkflowRunFile.deleted_at.is_(None),
    ).all()]


def get_file_rows_for_key(db: Session, tenant_id: int, object_key: str) -> list:
    """Live File rows of `tenant_id` whose storage object is `object_key`.

    Ported 1:1 from routers/files.py::_content_blob_bytes_allowed (exact key
    match OR the legacy `.../<key>` suffix form).
    """
    from sqlalchemy import or_
    return db.query(models.File).filter(
        models.File.tenant_id == tenant_id,
        models.File.deleted_at.is_(None),
        or_(models.File.storage_path == object_key,
            models.File.storage_path.like(f"%/{object_key}")),
    ).all()


def get_output_run_ids_for_key(db: Session, tenant_id: int, object_key: str) -> set:
    """Distinct WorkflowRun ids with a node output whose content_hash is
    `object_key`, scoped to `tenant_id` (ported 1:1; returned as a set of ids).
    """
    return {r[0] for r in db.query(
        models.WorkflowNodeOutput.workflow_run_id
    ).filter(
        models.WorkflowNodeOutput.tenant_id == tenant_id,
        models.WorkflowNodeOutput.content_hash == object_key,
    ).distinct().all()}


def get_run_ids_for_files(db: Session, file_ids: list) -> set:
    """WorkflowRun ids that carry ANY of `file_ids` as a run file (not
    soft-deleted). Ported 1:1; the caller keeps the non-empty guard.
    """
    return {r[0] for r in db.query(
        models.WorkflowRunFile.workflow_run_id
    ).filter(
        models.WorkflowRunFile.file_id.in_(file_ids),
        models.WorkflowRunFile.deleted_at.is_(None),
    ).all()}
