"""BUILD-LLM-CHAT-RECORDING-113 [V:1.1.3] — the tenant-admin read side.

Owner owner 12-02: "all data going through MOD MUST be logged. PERIOD" — and a
log nobody can read is not a log. These two routes are where a tenant sees
its OWN recorded model traffic:

    GET /v1/tenant/llm-usage/conversations      newest-first, keyset-paged
    GET /v1/tenant/llm-usage/conversations/{conversation_id}   one row

They sit on the SAME URL prefix as the existing tenant LLM usage roll-up
(`routers/llm_rate_limits.py`'s `usage_router`) so the surface reads as one
place to a user. They live in their OWN module because that router is PAID-
manifested (it imports the paid metering/charging services), while the
conversation log is shared code: CE writes the rows, so CE must also be able
to read them. Same gate as the roll-up: tenant admin (or platform admin),
never an ordinary member.

Posture:
  * TENANT PINNED — the tenant is the CALLER's own verified tenant, never a
    parameter. A platform admin calling this route still only sees the tenant
    they are acting inside; reading across to another tenant's text is a
    separate, platform-admin-only surface that does not exist here.
  * PAGED — keyset cursor (`cursor=<last id>`), hard 200-row ceiling. Never a
    full-table read.
  * REDACTED — key attribution is an id label only; no key material exists in
    the row, and none is derived here.
  * SOFT-deleted rows (a DSAR erasure or a retention expiry) are not returned.
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

import models
from dependencies import get_db, get_current_user
from services import conversation_log_access as cla
from services import conversation_recording as cr
from services import log_protection as lp

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tenant/llm-usage", tags=["LLM Usage"])


class LlmConversationListResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    tenant_id: Optional[int] = None
    days: Optional[int] = None
    count: Optional[int] = None
    next_cursor: Optional[int] = None
    # The recording-failure counter, surfaced so a broken log is visible in the
    # same view that reads the log (a silent break cannot hide).
    record_failures: Optional[int] = None
    items: Optional[list] = None


class LlmConversationEraseRequest(BaseModel):
    """DSAR erase selector: at least one of user_id / tenant_id."""
    user_id: Optional[int] = None
    tenant_id: Optional[int] = None


class LlmConversationEraseResponse(BaseModel):
    erased: int
    refused_hold: list = []


class LlmConversationDetailResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    conversation: Optional[dict] = None


class _Open(BaseModel):
    """Response shape that names the fields callers rely on and tolerates
    additions (additions-only contract)."""
    model_config = ConfigDict(extra="allow")


class ConversationExportResponse(_Open):
    tenant_id: Optional[int] = None
    days: Optional[int] = None
    count: Optional[int] = None
    truncated: Optional[bool] = None
    items: Optional[list] = None


class ConversationVerifyResponse(_Open):
    tenant_id: Optional[int] = None
    checked: Optional[int] = None
    breaks: Optional[list] = None
    link_anomalies: Optional[int] = None
    unverifiable: Optional[int] = None
    chain_ok: Optional[bool] = None


class ConversationReadersResponse(_Open):
    tenant_id: Optional[int] = None
    capability: Optional[str] = None
    readers: Optional[list] = None


class ConversationReaderChangeResponse(_Open):
    user_id: Optional[int] = None
    granted: Optional[bool] = None
    already_granted: Optional[bool] = None
    revoked: Optional[int] = None


def _require_tenant_admin(current_user: models.User) -> models.User:
    """Tenant-admin gated, matching GET /v1/tenant/llm-usage: ordinary members
    can use the model endpoint, the recorded traffic is an admin view."""
    # The codebase's tenant-admin idiom (routers/assistant.py:_is_tenant_admin,
    # services/mfa_enforcement.is_tenant_admin): the tenant root admin is the
    # user with parent_user_id IS NULL. There is no `User.is_tenant_admin`
    # attribute, so checking one 403'd every real tenant admin.
    if not (getattr(current_user, "is_platform_admin", False)
            or getattr(current_user, "parent_user_id", None) is None):
        raise HTTPException(status_code=403, detail="Tenant admin only")
    if getattr(current_user, "tenant_id", None) is None:
        raise HTTPException(status_code=400, detail="No tenant for this user")
    return current_user


@router.get("/conversations", response_model=LlmConversationListResponse)
def get_conversations(request: Request, days: int = 30, model: Optional[str] = None,
                      user_id: Optional[int] = None, limit: int = 50,
                      cursor: Optional[int] = None,
                      include_bodies: bool = False,
                      reason: Optional[str] = None,
                      current_user: models.User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    """This tenant's recorded model conversations, newest first.

    `cursor` is the last id of the previous page (keyset paging, so a page
    cannot shift under a concurrent write the way an OFFSET page does).

    Metadata only by default (a tenant admin can always see counts, model,
    time, user, tokens). `include_bodies=true` returns the decrypted bodies
    and needs the `read_conversation_bodies` capability plus a `reason` of at
    least 8 characters; every such read is audited.
    """
    _require_tenant_admin(current_user)
    if include_bodies:
        return cla.read_list(
            db, current_user, reason=reason, days=days, model=model,
            user_id=user_id, limit=limit, cursor=cursor, request=request)
    return cr.list_conversations(
        db, tenant_id=int(current_user.tenant_id), days=days, model=model,
        user_id=user_id, limit=limit, cursor=cursor)


@router.get("/conversations/export", response_model=ConversationExportResponse)
def export_conversations(request: Request, days: int = 30,
                         model: Optional[str] = None,
                         user_id: Optional[int] = None,
                         reason: Optional[str] = None,
                         current_user: models.User = Depends(get_current_user),
                         db: Session = Depends(get_db)):
    """Bodies for an export (capability + reason + audit; max 1000 rows)."""
    _require_tenant_admin(current_user)
    return cla.read_export(db, current_user, reason=reason, days=days,
                           model=model, user_id=user_id, request=request)


@router.get("/conversations/verify", response_model=ConversationVerifyResponse)
def verify_conversation_chain(current_user: models.User = Depends(get_current_user),
                              db: Session = Depends(get_db)):
    """Walk THIS tenant's tamper-evidence chain and report breaks. Tenant admin
    only, tenant-pinned, read-only; it never returns a body."""
    _require_tenant_admin(current_user)
    return lp.verify_chain(db, int(current_user.tenant_id))


class ConversationReaderRequest(BaseModel):
    user_id: int


@router.get("/conversations/readers", response_model=ConversationReadersResponse)
def list_conversation_readers(current_user: models.User = Depends(get_current_user),
                              db: Session = Depends(get_db)):
    """Who holds the body-read capability in this tenant (default: nobody)."""
    _require_tenant_admin(current_user)
    return cla.list_readers(db, int(current_user.tenant_id))


@router.post("/conversations/readers", status_code=201,
             response_model=ConversationReaderChangeResponse)
def add_conversation_reader(body: ConversationReaderRequest, request: Request,
                            current_user: models.User = Depends(get_current_user),
                            db: Session = Depends(get_db)):
    """The tenant admin names a conversation reader (audited grant)."""
    _require_tenant_admin(current_user)
    return cla.grant_reader(db, current_user, body.user_id, request=request)


@router.delete("/conversations/readers/{user_id}",
               response_model=ConversationReaderChangeResponse)
def remove_conversation_reader(user_id: int, request: Request,
                               current_user: models.User = Depends(get_current_user),
                               db: Session = Depends(get_db)):
    """Withdraw a conversation reader (audited revoke)."""
    _require_tenant_admin(current_user)
    return cla.revoke_reader(db, current_user, user_id, request=request)


@router.get("/conversations/{conversation_id}/bodies",
            response_model=LlmConversationDetailResponse)
def get_conversation_bodies(conversation_id: int, request: Request,
                            reason: Optional[str] = None,
                            current_user: models.User = Depends(get_current_user),
                            db: Session = Depends(get_db)):
    """One call WITH its decrypted bodies: capability + reason + audit row +
    marking gate. 403 without the capability, 422 without a reason."""
    _require_tenant_admin(current_user)
    return {"conversation": cla.read_one(
        db, current_user, conversation_id, reason=reason, request=request)}


@router.get("/conversations/{conversation_id}",
            response_model=LlmConversationDetailResponse)
def get_conversation(conversation_id: int,
                     current_user: models.User = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    """One recorded call, still pinned to the caller's tenant: an id from
    another tenant is a 404, never a leak and never a 200."""
    _require_tenant_admin(current_user)
    row = cr.get_one(db, tenant_id=int(current_user.tenant_id),
                     conversation_id=conversation_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"conversation": row}


@router.post("/conversations/erase", response_model=LlmConversationEraseResponse)
def erase_conversations(body: LlmConversationEraseRequest,
                        current_user: models.User = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    """DSAR erase (platform admin only): hard-delete every recorded model
    conversation for a user_id and/or tenant_id. A tenant under an active
    legal hold refuses the erasure (`refused_hold` lists it, `erased` is 0).
    One audit row records the erase (counts + selector, never content)."""
    if not getattr(current_user, "is_platform_admin", False):
        raise HTTPException(status_code=403, detail="Platform admin only")
    if body.user_id is None and body.tenant_id is None:
        raise HTTPException(status_code=422,
                            detail="user_id or tenant_id is required")
    return cr.erase_subject(db, user_id=body.user_id,
                            tenant_id=body.tenant_id,
                            actor_user_id=current_user.id)
