#!/usr/bin/env python3
"""suite_card.py — the suite CARD: `GET /v1/suites/{id}/card` (12-17.APP-SUITES).

openspec change app-suites-and-packages, design §3. Pure READ-side
aggregation over data the platform already holds — one readable answer to
"what is Dorothy, all of it?". No caching in v1; compute-on-read, bounded by
membership size.

Sections (design §3):
  identity    suite row + anchor app row (name, scopes/routes from
              apps.allowed_* / routes) — anchor gated like any app read
  stacks      each member stack: name, status/desired_state, worker label
              (reported as a requirement, never a hard pin), health rollup
              from services.stack_observation.stack_health_grade
  services    stored compose spec: services, images, env NAMES, declared ports
  connections env-URL scan (sanitised URLs, which member points at which),
              served-model bindings (stack_model_endpoint.served_models),
              mesh endpoint NAMES (MagicDNS), egress allowlist entries
  secrets     NAMES + refs only (x-mod.secrets declarations + `vault:`-shaped
              env values) — NEVER values
  requirements accelerator declarations + worker label — from the stack row
  endpoints   mesh MagicDNS names per service; FQDN shown ONLY where ingress
              exists today (tls_config auto/byo declarations)

REDACTION (proposal Security design review): suite membership must NOT grant
access beyond the caller's existing permissions, so per-member read rights
are re-checked at card time against the SAME gates those objects answer to
elsewhere:
  * stack members — the persistent-stacks router-wide gate
    (permissions.check_user_platform_capability(STACK_AUTHOR), admin bypass);
  * app members + the anchor — the apps-router read gate
    (resource_permissions.authorize(TENANT, "manage_settings")).
A member the caller cannot read is OMITTED with a count note — no existence
oracle, never summarized.

Secrets discipline: nothing in the card carries a secret VALUE, a vault
content, a mesh key or an agent key — names and shapes only. Env values are
scanned for URL shape and sanitised (userinfo/query/fragment stripped — a URL
may carry credentials); vault refs are carried as the normalized ref (path or
named secret), exactly what routers/persistent_stacks._shared._parse_secret_refs
produces (lazy-imported so there is ONE parser of secret shape).

Apps carry no stored compose of their own, so app members contribute their
identity row only (their footprint IS their stack via apps.stack_id, which
the stack member section already covers when declared).
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel
from sqlalchemy.orm import Session

import models
import permissions

from services.stack_model_endpoint import served_models
# stack_observation.py is DENIED in the CE manifest (stack-health observation
# cluster), so a bare import here would crash every CE worker at startup. The
# closure guard (open-core/tests/test_ce_python_import_closure_against_denied_modules.py)
# accepts shape 1: import inside try/except ImportError with a failure handler. In
# CE the symbol becomes None and the call site falls back to {} (StackSection.health
# is Dict[str, Optional[str]], so empty is the natural "no health data" value). Paid
# keeps the real import; CE ships no stack-health data (nothing given away).
try:
    from services.stack_observation import stack_health_grade
except ImportError:
    stack_health_grade = None

# URL shape for the env-URL scan (scheme://...). Env values are NOT
# secret-free by assumption — every URL that survives into the card is
# SANITISED (_sanitise_url: userinfo/query/fragment stripped).
_URL_RE = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)

# Lazy-imported from routers/persistent_stacks/_shared.py inside the build
# (service -> router import deferred to avoid a cycle; ONE parser of secret
# shape and ONE synthesiser of mesh names stay authoritative).


# ---------------------------------------------------------------------------
# Response models (house rule: they live with the service)
# ---------------------------------------------------------------------------
class StackSection(BaseModel):
    member_id: int
    name: str
    status: str
    desired_state: str
    worker: Optional[str] = None          # reported label, NEVER a pin
    health: Dict[str, Optional[str]] = {}


class AnchorAppSection(BaseModel):
    id: int
    name: Optional[str] = None
    status: Optional[str] = None
    hostname: Optional[str] = None
    allowed_workflow_ids: List[int] = []
    allowed_folder_ids: List[int] = []
    routes: Optional[Any] = None


class ServiceSection(BaseModel):
    stack_member_id: int
    service: str
    image: Optional[str] = None
    env_names: List[str] = []
    ports: Optional[Any] = None


class EnvUrlSection(BaseModel):
    member_kind: str
    member_id: int
    env: str
    target: Optional[str] = None          # sanitised scheme://host[:port]/path
    kind: str = "other"                   # llm | mesh | other
    points_at: Optional[str] = None       # display name of the member pointed at


class ServedModelsSection(BaseModel):
    stack_member_id: int
    models: List[str] = []


class MeshEndpointsSection(BaseModel):
    stack_member_id: int
    endpoints: Dict[str, str] = {}        # service -> MagicDNS NAME


class EgressSection(BaseModel):
    stack_member_id: int
    policy: Dict[str, Any] = {}


class SecretRefSection(BaseModel):
    stack_member_id: int
    service: Optional[str] = None
    env: str
    ref: str                              # normalized ref — NAME/shape, never value


class RequirementSection(BaseModel):
    stack_member_id: int
    target_worker: Optional[str] = None
    accelerators: Optional[Any] = None


class EndpointSection(BaseModel):
    stack_member_id: int
    mesh: Dict[str, str] = {}             # service -> MagicDNS NAME
    fqdn: Dict[str, str] = {}             # service -> host (ingress exists today)


class AppMemberSection(BaseModel):
    member_id: int
    name: Optional[str] = None
    status: Optional[str] = None
    hostname: Optional[str] = None


class RedactionNote(BaseModel):
    stack_members: int = 0
    app_members: int = 0
    anchor_app: bool = False


class SuiteCard(BaseModel):
    suite: Dict[str, Any]
    identity: Dict[str, Any]              # {"anchor_app": {...} | None}
    stacks: List[StackSection] = []
    services: List[ServiceSection] = []
    connections: Dict[str, List[Any]] = {}
    secrets: List[SecretRefSection] = []
    requirements: List[RequirementSection] = []
    endpoints: List[EndpointSection] = []
    redacted: RedactionNote = RedactionNote()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _compose_services(stack: models.PersistentStack) -> Dict[str, Any]:
    spec = stack.compose_spec if isinstance(stack.compose_spec, dict) else {}
    services = spec.get("services")
    return services if isinstance(services, dict) else {}


def _env_of(service: Any) -> Dict[str, Any]:
    """The compose `environment` block as {NAME: value}: compose stores it
    either as a mapping or as a list of `K=V` strings — accept both."""
    env = service.get("environment") if isinstance(service, dict) else None
    if isinstance(env, dict):
        return {str(k): v for k, v in env.items()}
    out: Dict[str, Any] = {}
    if isinstance(env, list):
        for item in env:
            if isinstance(item, str) and "=" in item:
                k, _, v = item.partition("=")
                out[k.strip()] = v
    return out


def _sanitise_url(url: str) -> Optional[str]:
    """scheme://host[:port]/path ONLY — userinfo, query and fragment stripped
    (URLs may carry credentials/tokens; the card never echoes them)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if not parts.scheme or not parts.hostname:
        return None
    host = parts.hostname
    if parts.port:
        host = f"{host}:{parts.port}"
    path = parts.path or ""
    return f"{parts.scheme}://{host}{path}"


def _can_read_stacks(db: Session, user: models.User) -> bool:
    """The persistent-stacks router-wide read gate (admin bypass happens
    inside the capability check)."""
    return permissions.check_user_platform_capability(
        db, user.id, permissions.STACK_AUTHOR)


def _can_read_apps(db: Session, user: models.User) -> bool:
    """The apps-router read gate (require_capability(TENANT, manage_settings))."""
    from resource_permissions import authorize
    return bool(authorize(db, user, models.ResourceType.TENANT,
                          "manage_settings"))


def _app_section(db: Session, user: models.User, app: models.App
                 ) -> Optional[Dict[str, Any]]:
    """An app's card row, or None when the caller may not read apps (the
    member is then OMITTED with a count — no existence oracle)."""
    if not _can_read_apps(db, user):
        return None
    return {
        "id": app.id,
        "name": app.name,
        "status": app.status,
        "hostname": app.hostname,
        "allowed_workflow_ids": list(app.allowed_workflow_ids or []),
        "allowed_folder_ids": list(app.allowed_folder_ids or []),
        "routes": app.routes,
    }


# ---------------------------------------------------------------------------
# The card
# ---------------------------------------------------------------------------
def build_card(db: Session, user: models.User,
               suite: models.AppSuite) -> SuiteCard:
    members = (
        db.query(models.AppSuiteMember)
        .filter(models.AppSuiteMember.suite_id == suite.id,
                models.AppSuiteMember.deleted_at.is_(None))
        .order_by(models.AppSuiteMember.member_kind.asc(),
                  models.AppSuiteMember.member_id.asc())
        .all()
    )
    stack_ids = [m.member_id for m in members if m.member_kind == "stack"]
    app_ids = [m.member_id for m in members if m.member_kind == "app"]

    can_stacks = _can_read_stacks(db, user)
    can_apps = _can_read_apps(db, user)

    # Resolve member targets IN-TENANT and live; a member whose target is
    # gone (stack torn down / app deleted since declaration) is skipped —
    # it is no longer part of the footprint.
    stacks: List[models.PersistentStack] = []
    if stack_ids:
        q = (db.query(models.PersistentStack)
             .filter(models.PersistentStack.tenant_id == user.tenant_id,
                     models.PersistentStack.id.in_(stack_ids),
                     models.PersistentStack.status != "deleted"))
        stacks = q.all() if can_stacks else []
    apps: List[models.App] = []
    if app_ids and can_apps:
        apps = (db.query(models.App)
                .filter(models.App.tenant_id == user.tenant_id,
                        models.App.id.in_(app_ids),
                        models.App.deleted_at.is_(None))
                .all())

    # -- identity -----------------------------------------------------------
    suite_row = {
        "id": suite.id,
        "tenant_id": suite.tenant_id,
        "name": suite.name,
        "slug": suite.slug,
        "description": suite.description,
        "anchor_app_id": suite.anchor_app_id,
        "created_at": suite.created_at.isoformat() if suite.created_at else None,
        "updated_at": suite.updated_at.isoformat() if suite.updated_at else None,
    }
    anchor_section = None
    anchor_redacted = False
    if suite.anchor_app_id is not None:
        anchor = (
            db.query(models.App)
            .filter(models.App.id == suite.anchor_app_id,
                    models.App.tenant_id == user.tenant_id,
                    models.App.deleted_at.is_(None))
            .first()
        )
        if anchor is not None and can_apps:
            anchor_section = _app_section(db, user, anchor)
        elif anchor is not None:
            # exists but the caller may not read apps -> OMIT with the count
            anchor_redacted = True

    # Redaction counts members OMITTED FOR READ RIGHTS (design §3: "a member
    # the caller cannot read is omitted with a count note"). A member whose
    # target is simply GONE (stack torn down / app deleted since declaration)
    # is skipped silently — it is no longer part of the footprint, and the
    # count note would imply a permission story that did not happen.
    redacted = RedactionNote(
        stack_members=len(stack_ids) if not can_stacks else 0,
        app_members=len(app_ids) if not can_apps else 0,
        anchor_app=anchor_redacted,
    )
    card = SuiteCard(suite=suite_row,
                     identity={"anchor_app": anchor_section},
                     redacted=redacted)
    # Connection keys are ALWAYS present (empty when nothing is readable) so
    # the payload shape is stable for consumers and for the redaction tests.
    card.connections = {
        "env_urls": [], "served_models": [], "mesh_endpoints": [],
        "egress": [], "app_members": [],
    }

    # -- app member rows (identity only; gated by the apps read ALONE — an
    #    app row does not depend on stack-read rights) -----------------------
    card.connections["app_members"] = [
        AppMemberSection(member_id=ap.id, name=ap.name, status=ap.status,
                         hostname=ap.hostname).model_dump()
        for ap in apps
    ]

    if not can_stacks:
        # Every stack-derived section omitted with the count note (design §3:
        # "a member the caller cannot read is omitted with a count note").
        return card

    # -- mesh-name match table (for env-URL "points at which member") --------
    from routers.persistent_stacks._shared import _stack_mesh_endpoints
    mesh_by_host: Dict[str, str] = {}      # host -> display label
    for st in stacks:
        for svc, entry in (_stack_mesh_endpoints(st) or {}).items():
            name = (entry or {}).get("magicdns_name")
            if name:
                mesh_by_host[str(name)] = f"stack {st.id}/{svc}"
    for ap in apps:
        if ap.hostname:
            mesh_by_host[str(ap.hostname)] = f"app {ap.id}"

    # -- per-stack sections --------------------------------------------------
    from routers.persistent_stacks._shared import _parse_secret_refs
    env_urls: List[EnvUrlSection] = []
    served: List[ServedModelsSection] = []
    mesh_eps: List[MeshEndpointsSection] = []
    egress: List[EgressSection] = []

    for st in stacks:
        card.stacks.append(StackSection(
            member_id=st.id, name=st.name, status=st.status,
            desired_state=getattr(st, "desired_state", None) or "running",
            worker=st.target_worker,
            health=(stack_health_grade(db, st) or {}) if stack_health_grade else {},
        ))
        card.requirements.append(RequirementSection(
            stack_member_id=st.id, target_worker=st.target_worker,
            accelerators=st.accelerator_requirements,
        ))
        if isinstance(st.egress_policy, dict) and st.egress_policy:
            egress.append(EgressSection(stack_member_id=st.id,
                                        policy=st.egress_policy))

        services = _compose_services(st)
        secret_refs = _parse_secret_refs(st.compose_spec) or {}
        for svc_name, svc in services.items():
            env = _env_of(svc)
            card.services.append(ServiceSection(
                stack_member_id=st.id, service=str(svc_name),
                image=svc.get("image") if isinstance(svc, dict) else None,
                env_names=sorted(env.keys()),
                ports=svc.get("ports") if isinstance(svc, dict) else None,
            ))
            # secret refs: declared x-mod.secrets block (normalized ref)
            for env_name, ref in (secret_refs.get(svc_name) or {}).items():
                ref_str = ref if isinstance(ref, str) else \
                    str((ref or {}).get("secret", ""))
                if ref_str:
                    card.secrets.append(SecretRefSection(
                        stack_member_id=st.id, service=str(svc_name),
                        env=str(env_name), ref=ref_str))
            # secret refs: raw `vault:`-shaped env values (NAME + ref only)
            for env_name, value in env.items():
                if isinstance(value, str) and value.startswith("vault:"):
                    card.secrets.append(SecretRefSection(
                        stack_member_id=st.id, service=str(svc_name),
                        env=str(env_name), ref=value[len("vault:"):]))
                # env-URL scan (sanitised; membership points resolved)
                if isinstance(value, str) and _URL_RE.match(value):
                    target = _sanitise_url(value)
                    try:
                        host = urlsplit(value).hostname if target else None
                    except ValueError:
                        host = None
                    kind = "other"
                    points_at = None
                    if target:
                        path = urlsplit(target).path or ""
                        if "/v1/llm" in path:
                            kind = "llm"
                        elif host and host in mesh_by_host:
                            kind = "mesh"
                            points_at = mesh_by_host[host]
                    env_urls.append(EnvUrlSection(
                        member_kind="stack", member_id=st.id,
                        env=str(env_name), target=target, kind=kind,
                        points_at=points_at))

        models_served = served_models(st) or []
        if models_served:
            served.append(ServedModelsSection(stack_member_id=st.id,
                                              models=list(models_served)))
        # -- endpoints (design §3): the mesh MagicDNS NAME per reachable
        #    service, and the FQDN ONLY where ingress exists today (a stored
        #    tls_config declaration carrying an fqdn). Stored data only —
        #    no runtime dial URLs, compute-on-read, v1.
        raw_mesh = _stack_mesh_endpoints(st) or {}
        mesh_names = {str(s): (e or {}).get("magicdns_name")
                      for s, e in raw_mesh.items()
                      if (e or {}).get("magicdns_name")}
        if mesh_names:
            mesh_eps.append(MeshEndpointsSection(stack_member_id=st.id,
                                                 endpoints=mesh_names))
        tls = st.tls_config if isinstance(st.tls_config, dict) else {}
        fqdn = {str(s): str((v or {}).get("fqdn") or "").strip()
                for s, v in tls.items()
                if isinstance(v, dict) and str(v.get("fqdn") or "").strip()}
        if mesh_names or fqdn:
            card.endpoints.append(EndpointSection(
                stack_member_id=st.id, mesh=mesh_names, fqdn=fqdn))

    card.connections["env_urls"] = [e.model_dump() for e in env_urls]
    card.connections["served_models"] = [s.model_dump() for s in served]
    card.connections["mesh_endpoints"] = [m.model_dump() for m in mesh_eps]
    card.connections["egress"] = [e.model_dump() for e in egress]
    return card
