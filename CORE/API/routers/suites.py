#!/usr/bin/env python3
"""suites.py — app suites: named, tenant-owned GROUPS (12-17.APP-SUITES).

openspec change app-suites-and-packages (owner-approved 12-17). A suite IS
the group; the model card (`GET /v1/suites/{id}/card`, task 1.3/1.4) is an
attribute of the group (owner Q4), and the api-grammar lifecycle operations
act on the same membership record when that lane builds.

Auth posture (task 0.3 — identical to the persistent-stacks routers):
  * router-wide: `require_active_and_onboarded_user` — the same gate the
    repo-registry router and the design review require ("same auth as
    stack creation: active + onboarded user").
  * writes: `require_platform_capability(STACK_AUTHOR)` — the BEARER-leg
    stack:author gate persistent-stacks uses for user writes
    (delegated-stack-authoring §2.1; admin bypass inside the check). NOT
    `require_stack_author_key`, which is the API-key-only variant for the
    six operational stack routes — suite membership is a human/dashboard
    surface, so the bearer-leg gate is the correct mirror.

Tenant scoping: every query filters on the caller's tenant (the suite row
carries tenant_id); cross-tenant probes get a bare 404 — no existence oracle
(proposal.md, Security design review). CE + paid (owner 12-17): this router
ships in both editions; no store/publishing surface anywhere.
"""
from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends

import models
import permissions
from dependencies import (get_db, require_active_and_onboarded_user,
                          require_platform_capability)
from services import suite_service as svc
from services import suite_card as card_service
from services import suite_suggest as suggest_service

router = APIRouter(
    tags=["Suites"],
    dependencies=[Depends(require_active_and_onboarded_user)],
)

# The bearer-leg stack:author write gate (same capability verdict the
# persistent-stacks routers reach via require_stack_author_capability_or_
# deploy_key on the bearer leg; admins bypass inside the check).
_require_suite_write = require_platform_capability(permissions.STACK_AUTHOR)


# ---------------------------------------------------------------------------
# Suite CRUD
# ---------------------------------------------------------------------------
@router.get("/", response_model=List[svc.SuiteRead])
def list_suites(
    db=Depends(get_db),
    current_user: models.User = Depends(require_active_and_onboarded_user),
):
    """Live suites of the caller's tenant, oldest first."""
    return svc.list_suites(db, current_user)


@router.post("/", response_model=svc.SuiteRead,
             dependencies=[Depends(_require_suite_write)])
def create_suite(
    payload: svc.SuiteCreate,
    db=Depends(get_db),
    current_user: models.User = Depends(require_active_and_onboarded_user),
):
    """Create a suite. Slug is derived from the name when omitted; unique
    per tenant among live rows (409 otherwise)."""
    return svc.create_suite(db, current_user, payload)


@router.get("/{suite_id}", response_model=svc.SuiteRead)
def get_suite(
    suite_id: int,
    db=Depends(get_db),
    current_user: models.User = Depends(require_active_and_onboarded_user),
):
    suite = svc.get_suite(db, current_user, suite_id)
    return suite


@router.patch("/{suite_id}", response_model=svc.SuiteRead,
              dependencies=[Depends(_require_suite_write)])
def update_suite(
    suite_id: int,
    payload: svc.SuiteUpdate,
    db=Depends(get_db),
    current_user: models.User = Depends(require_active_and_onboarded_user),
):
    suite = svc.update_suite(db, current_user, suite_id, payload)
    return suite


@router.delete("/{suite_id}", response_model=svc.SuiteRead,
               dependencies=[Depends(_require_suite_write)])
def delete_suite(
    suite_id: int,
    db=Depends(get_db),
    current_user: models.User = Depends(require_active_and_onboarded_user),
):
    """Soft-delete the suite and its live members (nothing is hard-deleted)."""
    suite = svc.delete_suite(db, current_user, suite_id)
    return suite


# ---------------------------------------------------------------------------
# Membership — human-declared (owner decision 3); confirmed_at + audit on add
# ---------------------------------------------------------------------------
@router.get("/{suite_id}/members", response_model=List[svc.SuiteMemberRead])
def list_members(
    suite_id: int,
    db=Depends(get_db),
    current_user: models.User = Depends(require_active_and_onboarded_user),
):
    return svc.list_members(db, current_user, suite_id)


@router.post("/{suite_id}/members", response_model=svc.SuiteMemberRead,
             dependencies=[Depends(_require_suite_write)])
def add_member(
    suite_id: int,
    payload: svc.SuiteMemberAdd,
    db=Depends(get_db),
    current_user: models.User = Depends(require_active_and_onboarded_user),
):
    """Declare a member (an app or a stack, tenant-local id). The target
    must be live and in the caller's tenant (bare 404 otherwise); duplicates
    are 409. This endpoint IS the human declaration — confirmed_at is
    stamped; the P2 suggestion scan never writes here."""
    return svc.add_member(db, current_user, suite_id, payload)


@router.delete("/{suite_id}/members/{member_row_id}",
               response_model=svc.SuiteMemberRead,
               dependencies=[Depends(_require_suite_write)])
def remove_member(
    suite_id: int,
    member_row_id: int,
    db=Depends(get_db),
    current_user: models.User = Depends(require_active_and_onboarded_user),
):
    """Soft-delete one membership row (the row's own id)."""
    return svc.remove_member(db, current_user, suite_id, member_row_id)


# ---------------------------------------------------------------------------
# The card (task 1.3/1.4) — pure read-side aggregation (design §3)
# ---------------------------------------------------------------------------
@router.get("/{suite_id}/card", response_model=card_service.SuiteCard)
def get_card(
    suite_id: int,
    db=Depends(get_db),
    current_user: models.User = Depends(require_active_and_onboarded_user),
):
    """The suite's model card: identity / stacks / services / connections /
    secret NAMES / requirements / endpoints in one payload.

    Read gate = the router-wide active+onboarded gate (a card must never
    demand more than reading its members already demands). Per-member read
    rights are re-checked INSIDE the aggregation (design §3 redaction):
    members the caller cannot read are omitted with a count note — suite
    membership never grants access beyond the caller's existing permissions.
    """
    suite = svc.get_suite(db, current_user, suite_id)
    return card_service.build_card(db, current_user, suite)


# ---------------------------------------------------------------------------
# suggest-connections (task 2.1/2.2) — READ-ONLY scan (design §4)
# ---------------------------------------------------------------------------
@router.post("/{suite_id}/suggest-connections",
             response_model=suggest_service.SuggestResult)
def suggest_connections(
    suite_id: int,
    db=Depends(get_db),
    current_user: models.User = Depends(require_active_and_onboarded_user),
):
    """Proposals `[{kind, target, evidence[], confidence}]` for connections
    the platform can already see but that are not members yet.

    READ-ONLY BY CONSTRUCTION (owner decision 3): the scan writes NOTHING —
    no membership rows, no confirmed_at, no audit. A human acts on a
    proposal through the normal member endpoint, which stamps confirmed_at +
    audit. Redaction follows the card's posture: proposals naming objects
    the caller cannot read are omitted — no existence oracle.
    """
    suite = svc.get_suite(db, current_user, suite_id)
    return suggest_service.build_suggestions(db, current_user, suite)
