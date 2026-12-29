#!/usr/bin/env python3
"""suite_suggest.py — suggest-connections (12-17.APP-SUITES, design §4).

`POST /v1/suites/{id}/suggest-connections` is a READ-ONLY SCAN: it returns
proposals `[{kind, target, evidence[], confidence}]` and writes NOTHING.
Membership stays human-declared — a human adds a proposed member through the
normal member endpoint, which stamps `confirmed_at` + audit (owner decision
3). This module must never commit, never mint, never touch confirmed_at.

The four heuristics (design §4), all in-tenant:

  1. app_stack_link  — an app member's `apps.stack_id` points at a stack that
                       is not yet a member (confidence: high — the platform
                       already knows the link).
  2. env_url         — a readable member stack's env value URL (sanitised by
                       the ONE scanner in services.suite_card) whose host is
                       another tenant stack's mesh MagicDNS name (medium).
  3. served_model    — a readable member stack declares an env NAME ending in
                       MODEL whose value equals a non-member stack's
                       `served_models()` output (high — exact name match).
  4. mesh_acl_edge   — a readable member stack's egress allowlist
                       (x-mod.egress hosts entries) names a host that is a
                       non-member stack's mesh name (medium — display names
                       only; the ACL itself stays computed at deploy).

REDACTION follows the card's posture exactly (design §3): the same read gates
(services.suite_card._can_read_stacks / _can_read_apps — the persistent-
stacks capability and the apps-router TENANT:manage_settings authorize()),
and every proposal that would NAME an object the caller cannot read is
OMITTED — no existence oracle, never summarized. A caller without stack-read
rights therefore gets an empty proposal list: every heuristic targets a
stack.

Secrets discipline: env VALUES are never echoed — only sanitised URLs (no
userinfo/query/fragment, the suite_card scanner) and, for heuristic 3, the
MODEL value itself (a model NAME is not a secret: it is the same string the
stack's served-model directory already publishes).
"""
from __future__ import annotations

from typing import Dict, List, Literal, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel
from sqlalchemy.orm import Session

import models

from services.suite_card import (_URL_RE, _can_read_apps, _can_read_stacks,
                                 _compose_services, _env_of, _sanitise_url)
from services.stack_model_endpoint import served_models

Confidence = Literal["high", "medium", "low"]
Kind = Literal["app_stack_link", "env_url", "served_model", "mesh_acl_edge"]


# ---------------------------------------------------------------------------
# Response models (house rule: they live with the service)
# ---------------------------------------------------------------------------
class SuggestionProposal(BaseModel):
    kind: Kind
    target: str                              # display label, e.g. "stack:48 (name)"
    target_stack_id: Optional[int] = None    # pointer for the human's add-member call
    evidence: List[str] = []
    confidence: Confidence


class SuggestResult(BaseModel):
    suite_id: int
    proposals: List[SuggestionProposal] = []


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _stack_label(st: models.PersistentStack) -> str:
    return f"stack:{st.id} ({st.name})"


def _mesh_name_index(stacks: List[models.PersistentStack]
                     ) -> Dict[str, models.PersistentStack]:
    """mesh MagicDNS name -> stack, over the SAME synthesiser the card and
    the ACL policy use (routers/persistent_stacks._shared)."""
    from routers.persistent_stacks._shared import _stack_mesh_endpoints
    out: Dict[str, models.PersistentStack] = {}
    for st in stacks:
        for entry in (_stack_mesh_endpoints(st) or {}).values():
            name = (entry or {}).get("magicdns_name")
            if name:
                out[str(name)] = st
    return out


def _member_stacks(db: Session, user: models.User,
                   stack_ids: List[int]) -> List[models.PersistentStack]:
    """Readable member stacks only — unreadable ones contribute nothing
    (they are omitted everywhere, not summarized)."""
    if not stack_ids or not _can_read_stacks(db, user):
        return []
    return (db.query(models.PersistentStack)
            .filter(models.PersistentStack.tenant_id == user.tenant_id,
                    models.PersistentStack.id.in_(stack_ids),
                    models.PersistentStack.status != "deleted")
            .order_by(models.PersistentStack.id.asc())
            .all())


def _member_apps(db: Session, user: models.User,
                 app_ids: List[int]) -> List[models.App]:
    if not app_ids or not _can_read_apps(db, user):
        return []
    return (db.query(models.App)
            .filter(models.App.tenant_id == user.tenant_id,
                    models.App.id.in_(app_ids),
                    models.App.deleted_at.is_(None))
            .order_by(models.App.id.asc())
            .all())


def _scan_env(st: models.PersistentStack):
    """(env_name, sanitised_url) pairs over one stack's compose env — the
    suite_card scanner is the ONE place URL shape/sanitisation is defined."""
    out = []
    for svc in _compose_services(st).values():
        for name, value in _env_of(svc).items():
            if isinstance(value, str) and _URL_RE.match(value):
                target = _sanitise_url(value)
                if target:
                    out.append((str(name), target))
    return out


# ---------------------------------------------------------------------------
# The scan (read-only: queries only, no session writes anywhere)
# ---------------------------------------------------------------------------
def build_suggestions(db: Session, user: models.User,
                      suite: models.AppSuite) -> SuggestResult:
    members = (
        db.query(models.AppSuiteMember)
        .filter(models.AppSuiteMember.suite_id == suite.id,
                models.AppSuiteMember.deleted_at.is_(None))
        .all()
    )
    stack_ids = [m.member_id for m in members if m.member_kind == "stack"]
    app_ids = [m.member_id for m in members if m.member_kind == "app"]

    member_stacks = _member_stacks(db, user, stack_ids)
    member_apps = _member_apps(db, user, app_ids)

    proposals: List[SuggestionProposal] = []
    if not _can_read_stacks(db, user):
        # Every heuristic targets a stack; with no stack-read rights every
        # proposal would name an unreadable object -> omit all (no oracle).
        return SuggestResult(suite_id=suite.id, proposals=[])

    # Candidate pool: readable, live, IN-TENANT stacks that are NOT members.
    nonmembers = (
        db.query(models.PersistentStack)
        .filter(models.PersistentStack.tenant_id == user.tenant_id,
                models.PersistentStack.status != "deleted")
        .order_by(models.PersistentStack.id.asc())
        .all()
    )
    # A declared member id is excluded even when the caller could not read
    # that member: the omission is a permission story, not a membership gap,
    # so the scan must never propose "adding" an already-declared member.
    nonmembers = [st for st in nonmembers if st.id not in set(stack_ids)]

    nm_by_host = _mesh_name_index(nonmembers)
    nm_served: Dict[str, models.PersistentStack] = {}   # model name -> stack
    for st in nonmembers:
        for m in served_models(st) or []:
            nm_served.setdefault(str(m), st)

    # -- 1. app -> stack link (apps.stack_id) --------------------------------
    for ap in member_apps:
        if not ap.stack_id:
            continue
        linked = next((st for st in nonmembers if st.id == ap.stack_id), None)
        if linked is not None:
            proposals.append(SuggestionProposal(
                kind="app_stack_link", target=_stack_label(linked),
                target_stack_id=linked.id,
                evidence=[f"app {ap.id} ('{ap.name}') links to this stack"],
                confidence="high"))

    # -- 2/3/4. per member-stack scans ---------------------------------------
    for st in member_stacks:
        env_scan = _scan_env(st)

        # 2. env-URL matching against non-member mesh names
        for env_name, target in env_scan:
            host = urlsplit(target).hostname   # target is sanitised: no userinfo
            hit = nm_by_host.get(host) if host else None
            if hit is not None:
                proposals.append(SuggestionProposal(
                    kind="env_url", target=_stack_label(hit),
                    target_stack_id=hit.id,
                    evidence=[f"stack {st.id} env {env_name} points at "
                              f"{target}, which is stack {hit.id}'s mesh name"],
                    confidence="medium"))

        # 3. served-model binding: env NAME ends in MODEL, value == a served
        #    model name (exact match — the model NAME is public directory data)
        for svc in _compose_services(st).values():
            for name, value in _env_of(svc).items():
                if not (isinstance(value, str) and name.upper().endswith("MODEL")):
                    continue
                hit = nm_served.get(value.strip())
                if hit is not None:
                    proposals.append(SuggestionProposal(
                        kind="served_model", target=_stack_label(hit),
                        target_stack_id=hit.id,
                        evidence=[f"stack {st.id} env {name} names model "
                                  f"'{value}'",
                                  f"stack {hit.id} serves '{value}'"],
                        confidence="high"))

        # 4. mesh-ACL edge: the member's egress allowlist names a host that
        #    is a non-member's mesh name (display names only)
        egress = st.egress_policy if isinstance(st.egress_policy, dict) else {}
        for svc_name, decl in egress.items():
            if not isinstance(decl, dict):
                continue
            for host in decl.get("hosts") or []:
                if not isinstance(host, str):
                    continue
                hit = nm_by_host.get(host.strip().lower())
                if hit is not None:
                    proposals.append(SuggestionProposal(
                        kind="mesh_acl_edge", target=_stack_label(hit),
                        target_stack_id=hit.id,
                        evidence=[f"stack {st.id} egress '{svc_name}' allows "
                                  f"'{host}'",
                                  f"'{host}' is stack {hit.id}'s mesh name"],
                        confidence="medium"))

    # Deterministic order: kind, then target id, then evidence.
    proposals.sort(key=lambda p: (p.kind, p.target_stack_id or 0,
                                  ";".join(p.evidence)))
    return SuggestResult(suite_id=suite.id, proposals=proposals)
