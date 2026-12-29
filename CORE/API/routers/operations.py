"""Operation catalogue endpoint (openspec: api-grammar, INC-1).

  * GET /v1/operations            — the full generated catalogue
  * GET /v1/operations/{op_id}    — one declared operation

Platform-admin only: this is the human review surface for the API grammar
(spec: operation-registry — "Generated catalogue and a non-code review
surface"). The catalogue carries SHAPE ONLY — ids, contracts' field names
and types, scopes, tiers, audit event names. It never carries secret
values (there are none in declarations by construction).

The Dashboard review page reads this endpoint (INC-1 hook); projections
(MCP tools, CLI commands) read the same registry from code side.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

import models
from dependencies import get_db, require_active_and_onboarded_user
from operation_registry import registry

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Operations"])


class OperationEntryOut(BaseModel):
    """One catalogue row — shape only, never secret values."""

    id: str
    required_identity: str
    tier: str
    scopes: List[str]
    audit_event: str
    summary: str
    input_contract: Optional[Dict[str, Any]] = None
    output_contract: Optional[Dict[str, Any]] = None


class OperationCatalogueOut(BaseModel):
    count: int
    operations: List[OperationEntryOut]


def _require_platform_admin(
    current_user: models.User = Depends(require_active_and_onboarded_user),
    db: Session = Depends(get_db),
) -> models.User:
    """Platform-admin gate (same posture as routers/platform_security_alerts)."""
    if not getattr(current_user, "is_platform_admin", False):
        raise HTTPException(status_code=403, detail="platform admin only")
    return current_user


@router.get("/operations", response_model=OperationCatalogueOut)
def list_operations(
    _admin: models.User = Depends(_require_platform_admin),
) -> Dict[str, Any]:
    """The generated operation catalogue (ids sorted)."""
    entries = registry.catalogue()
    return {
        "count": len(entries),
        "operations": entries,
    }


@router.get("/operations/{op_id:path}", response_model=OperationEntryOut)
def get_operation(
    op_id: str,
    _admin: models.User = Depends(_require_platform_admin),
) -> Dict[str, Any]:
    """One declared operation, or 404 — undeclared operations do not exist."""
    decl = registry.get(op_id)
    if decl is None:
        raise HTTPException(status_code=404, detail=f"no operation {op_id!r}")
    return decl.catalogue_entry()
