#!/usr/bin/env python3
"""suite_service.py — app suites: the named, tenant-owned GROUP (12-17.APP-SUITES).

openspec change app-suites-and-packages (owner-approved 12-17). A suite IS
the group; the model card (design §3, P1 task 1.3) is an attribute of the
group (owner Q4). This module holds the CRUD + membership mechanics AND the
request/response models (house rule: response models live in the service
module, not schemas.py, which other lanes own).

Posture (tasks.md 0.3/1.1/1.2):
* tenant-pinned everywhere — every query filters the caller's tenant;
  cross-tenant or missing ids answer a BARE 404 (no existence oracle);
* soft-delete ONLY (ISO 27001): removes stamp ``deleted_at``; nothing is
  ever hard-deleted. Deleting a suite soft-deletes its live members too;
* membership is HUMAN-DECLARED (owner decision 3): a member row added here
  IS the human declaration — ``confirmed_at`` is stamped now. The P2
  suggest-connections scan never writes;
* no secret-shaped columns anywhere (proposal review §): membership stores
  ids + tenant-local references only;
* audit: one AuditEvent per write (the repo-door pattern).

Errors are HTTPException (house style — the router stays thin); the caller's
write capability (stack:author, bearer-leg) is enforced by the ROUTER's
dependency, not here.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import List, Literal, Optional

from fastapi import HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import models

# Same slug rules as app hostnames (services/app_hostname.SLUG_RE): lower-
# case alnum + dashes, 1-63, no leading/trailing dash. Suite slugs are NOT
# hostnames, so the reserved-label registry does not apply.
SLUG_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")

MEMBER_KINDS = ("app", "stack")
MEMBER_ROLES = ("core", "dependency", "data", "integration")

_NOT_FOUND = HTTPException(
    status_code=status.HTTP_404_NOT_FOUND, detail="Not found")


# ---------------------------------------------------------------------------
# Request / response models (house rule: they live HERE, not schemas.py)
# ---------------------------------------------------------------------------
class SuiteCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    # Optional — derived from name (slugified) when omitted.
    slug: Optional[str] = Field(default=None, max_length=63)
    anchor_app_id: Optional[int] = None
    description: Optional[str] = Field(default=None, max_length=4000)


class SuiteUpdate(BaseModel):
    """Partial update; only the fields present are changed. Slug/name may
    not be blanked (min_length=1 on the explicit fields)."""
    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    slug: Optional[str] = Field(default=None, min_length=1, max_length=63)
    anchor_app_id: Optional[int] = None
    description: Optional[str] = Field(default=None, max_length=4000)


class SuiteMemberAdd(BaseModel):
    member_kind: Literal["app", "stack"]
    member_id: int
    role: Literal["core", "dependency", "data", "integration"] = "dependency"
    notes: Optional[str] = Field(default=None, max_length=2000)


class SuiteRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tenant_id: int
    name: str
    slug: str
    anchor_app_id: Optional[int] = None
    description: Optional[str] = None
    created_by_user_id: Optional[int] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    deleted_at: Optional[datetime] = None


class SuiteMemberRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    suite_id: int
    member_kind: str
    member_id: int
    role: str
    declared_by_user_id: Optional[int] = None
    notes: Optional[str] = None
    confirmed_at: Optional[datetime] = None
    created_at: datetime
    deleted_at: Optional[datetime] = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def slugify(name: str) -> str:
    """Lower-case, non-alnum runs -> dashes, trimmed (support_context rule)."""
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s


def _audit(db: Session, user: models.User, event: str,
           details: dict) -> None:
    db.add(models.AuditEvent(
        tenant_id=user.tenant_id, user_id=user.id,
        event_name=event, details=details))


def _validate_slug(slug: str) -> str:
    if not SLUG_RE.match(slug or ""):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="slug must be 1-63 chars: lower-case letters, digits and "
                   "single dashes, starting and ending alphanumeric.")
    return slug


def _live_suite(db: Session, user: models.User, suite_id: int
                ) -> models.AppSuite:
    """The caller's LIVE suite, or a bare 404 (cross-tenant probes get the
    same answer as missing ids — no existence oracle)."""
    suite = (
        db.query(models.AppSuite)
        .filter(models.AppSuite.id == suite_id,
                models.AppSuite.tenant_id == user.tenant_id,
                models.AppSuite.deleted_at.is_(None))
        .first()
    )
    if suite is None:
        raise _NOT_FOUND
    return suite


def _slug_taken(db: Session, user: models.User, slug: str,
                exclude_id: Optional[int] = None) -> bool:
    q = (db.query(models.AppSuite.id)
         .filter(models.AppSuite.tenant_id == user.tenant_id,
                 models.AppSuite.slug == slug,
                 models.AppSuite.deleted_at.is_(None)))
    if exclude_id is not None:
        q = q.filter(models.AppSuite.id != exclude_id)
    return q.first() is not None


def _validate_anchor(db: Session, user: models.User, anchor_app_id: int):
    """The anchor app must exist, be in the caller's tenant, and not be
    soft-deleted — anything else is a bare 404 (no existence oracle)."""
    app = (
        db.query(models.App)
        .filter(models.App.id == anchor_app_id,
                models.App.tenant_id == user.tenant_id,
                models.App.deleted_at.is_(None))
        .first()
    )
    if app is None:
        raise _NOT_FOUND
    return app


def _validate_member_target(db: Session, user: models.User,
                            member_kind: str, member_id: int):
    """Resolve the member target in-tenant (live only). Cross-tenant /
    missing / dead -> bare 404. Note the two soft-state shapes differ:
    Apps stamp ``deleted_at`` (SoftDeleteMixin); stacks tombstone via
    ``status == 'deleted'`` (the model's EXISTING lifecycle — no deleted_at
    column; persistent_stacks.py:617)."""
    if member_kind == "app":
        target = (
            db.query(models.App)
            .filter(models.App.id == member_id,
                    models.App.tenant_id == user.tenant_id,
                    models.App.deleted_at.is_(None))
            .first()
        )
    else:  # 'stack'
        target = (
            db.query(models.PersistentStack)
            .filter(models.PersistentStack.id == member_id,
                    models.PersistentStack.tenant_id == user.tenant_id,
                    models.PersistentStack.status != "deleted")
            .first()
        )
    if target is None:
        raise _NOT_FOUND
    return target


# ---------------------------------------------------------------------------
# Suite CRUD — one transaction per write (the repo-door pattern).
# ---------------------------------------------------------------------------
def list_suites(db: Session, user: models.User) -> List[models.AppSuite]:
    return (
        db.query(models.AppSuite)
        .filter(models.AppSuite.tenant_id == user.tenant_id,
                models.AppSuite.deleted_at.is_(None))
        .order_by(models.AppSuite.created_at.asc(), models.AppSuite.id.asc())
        .all()
    )


def get_suite(db: Session, user: models.User, suite_id: int
              ) -> models.AppSuite:
    return _live_suite(db, user, suite_id)


def create_suite(db: Session, user: models.User,
                 payload: SuiteCreate) -> models.AppSuite:
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="name must not be blank.")
    slug = _validate_slug(payload.slug.strip().lower()
                          if payload.slug else slugify(name))
    if payload.anchor_app_id is not None:
        _validate_anchor(db, user, payload.anchor_app_id)
    if _slug_taken(db, user, slug):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"A live suite with slug '{slug}' already "
                                   f"exists in this tenant.")
    suite = models.AppSuite(
        tenant_id=user.tenant_id,
        name=name,
        slug=slug,
        anchor_app_id=payload.anchor_app_id,
        description=payload.description,
        created_by_user_id=user.id,
    )
    db.add(suite)
    try:
        db.flush()  # assign id before the audit row references it
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"A live suite with slug '{slug}' already "
                                   f"exists in this tenant.")
    _audit(db, user, "APP_SUITE_CREATE",
           {"suite_id": suite.id, "name": suite.name, "slug": suite.slug,
            "anchor_app_id": suite.anchor_app_id})
    db.commit()
    return suite


def update_suite(db: Session, user: models.User, suite_id: int,
                 payload: SuiteUpdate) -> models.AppSuite:
    suite = _live_suite(db, user, suite_id)
    data = payload.model_dump(exclude_unset=True)

    if "name" in data and data["name"] is not None:
        name = data["name"].strip()
        if not name:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="name must not be blank.")
        suite.name = name
    if "slug" in data and data["slug"] is not None:
        slug = _validate_slug(data["slug"].strip().lower())
        if _slug_taken(db, user, slug, exclude_id=suite.id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A live suite with slug '{slug}' already exists in "
                       f"this tenant.")
        suite.slug = slug
    if "anchor_app_id" in data:
        if data["anchor_app_id"] is not None:
            _validate_anchor(db, user, data["anchor_app_id"])
        suite.anchor_app_id = data["anchor_app_id"]
    if "description" in data:
        suite.description = data["description"]

    suite.updated_at = datetime.now(timezone.utc)
    _audit(db, user, "APP_SUITE_UPDATE",
           {"suite_id": suite.id, "fields": sorted(data.keys())})
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="Slug collides with a live suite in this "
                                   "tenant.")
    return suite


def delete_suite(db: Session, user: models.User, suite_id: int
                 ) -> models.AppSuite:
    """Soft-delete the suite AND its live members (ISO 27001: nothing is
    hard-deleted; the members ride along so no live member is orphaned
    under a dead group)."""
    suite = _live_suite(db, user, suite_id)
    now = datetime.now(timezone.utc)
    members = (
        db.query(models.AppSuiteMember)
        .filter(models.AppSuiteMember.suite_id == suite.id,
                models.AppSuiteMember.deleted_at.is_(None))
        .all()
    )
    for m in members:
        m.deleted_at = now
    suite.deleted_at = now
    _audit(db, user, "APP_SUITE_DELETE",
           {"suite_id": suite.id, "slug": suite.slug,
            "members_soft_deleted": len(members)})
    db.commit()
    return suite


# ---------------------------------------------------------------------------
# Membership — human-declared; confirmed_at is stamped HERE (owner decision
# 3). The P2 suggestion scan never calls these.
# ---------------------------------------------------------------------------
def list_members(db: Session, user: models.User, suite_id: int
                 ) -> List[models.AppSuiteMember]:
    _live_suite(db, user, suite_id)
    return (
        db.query(models.AppSuiteMember)
        .filter(models.AppSuiteMember.suite_id == suite_id,
                models.AppSuiteMember.deleted_at.is_(None))
        .order_by(models.AppSuiteMember.created_at.asc(),
                  models.AppSuiteMember.id.asc())
        .all()
    )


def add_member(db: Session, user: models.User, suite_id: int,
               payload: SuiteMemberAdd) -> models.AppSuiteMember:
    suite = _live_suite(db, user, suite_id)
    _validate_member_target(db, user, payload.member_kind, payload.member_id)
    dup = (
        db.query(models.AppSuiteMember.id)
        .filter(models.AppSuiteMember.suite_id == suite.id,
                models.AppSuiteMember.member_kind == payload.member_kind,
                models.AppSuiteMember.member_id == payload.member_id,
                models.AppSuiteMember.deleted_at.is_(None))
        .first()
    )
    if dup is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{payload.member_kind} {payload.member_id} is already a "
                   f"live member of suite {suite.id}.")
    member = models.AppSuiteMember(
        suite_id=suite.id,
        member_kind=payload.member_kind,
        member_id=payload.member_id,
        role=payload.role,
        declared_by_user_id=user.id,
        notes=payload.notes,
        # HUMAN declaration (this endpoint IS the human act) — stamp now.
        confirmed_at=datetime.now(timezone.utc),
    )
    db.add(member)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="Member already live in this suite.")
    _audit(db, user, "APP_SUITE_MEMBER_ADD",
           {"suite_id": suite.id, "member_id": member.id,
            "member_kind": member.member_kind,
            "target": payload.member_id, "role": member.role})
    db.commit()
    return member


def remove_member(db: Session, user: models.User, suite_id: int,
                  member_row_id: int) -> models.AppSuiteMember:
    """Soft-delete one membership row (the row's own id, NOT the tenant-local
    member_id — the query is tenant-pinned through the suite)."""
    suite = _live_suite(db, user, suite_id)
    member = (
        db.query(models.AppSuiteMember)
        .filter(models.AppSuiteMember.id == member_row_id,
                models.AppSuiteMember.suite_id == suite.id,
                models.AppSuiteMember.deleted_at.is_(None))
        .first()
    )
    if member is None:
        raise _NOT_FOUND
    member.deleted_at = datetime.now(timezone.utc)
    _audit(db, user, "APP_SUITE_MEMBER_REMOVE",
           {"suite_id": suite.id, "member_id": member.id,
            "member_kind": member.member_kind, "target": member.member_id})
    db.commit()
    return member
