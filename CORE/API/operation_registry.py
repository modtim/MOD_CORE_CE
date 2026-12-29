"""Operation registry — the MOD API grammar (openspec: api-grammar, INC-1).

Every meaningful operation is DECLARED once, next to its route handler.
The declaration is the single source of truth for:

  * ``op_id``            — stable identifier, ``"<app>:<domain>.<action>"``
                           (e.g. ``scarecrow:repo.add``). Underscore-free
                           domain, dotted action.
  * ``contract``         — input/output contract (pydantic models or JSON
                           schema dicts). The catalogue exposes SHAPE only.
  * ``required_identity``— who may call: ``person``,
                           ``person-or-delegation`` (Rule 0 — an unattended
                           run must carry a recorded delegation; Q7), or
                           ``service`` (platform-internal only).
  * ``scopes``           — capability scopes the caller must hold.
  * ``tier``             — ``ce`` or ``paid``. CE builds do not contain
                           paid operations; a call to one answers "not part
                           of this edition" (NOT a runtime licence gate —
                           standing owner rule).
  * ``audit_event``      — the audit event name emitted when the operation
                           runs (actor, proxied-by, operation, target).

Usage (declaration next to the route):

    from operation_registry import operation, RequiredIdentity, Tier

    @router.post("/repos/{repo_id}/add")
    @operation(
        "scarecrow:repo.add",
        required_identity=RequiredIdentity.PERSON,
        scopes=("repo:admin",),
        tier=Tier.CE,
        audit_event="scarecrow.repo.add",
    )
    async def add_repo(...): ...

The collector is process-local and import-time: routers declare on import,
``main.py`` includes the catalogue router, and the Dashboard review surface
reads ``GET /v1/operations`` (platform admin only — the catalogue never
carries secret values, only shapes and ids).

Design constraints honoured here:
    * Pure stdlib + typing — importing this module has NO import-time side
      effects on the app, no DB, no Keycloak (matches api_conventions.py).
    * Drift is a build failure, not a review comment: duplicate op ids,
      malformed ids, unknown identity/tier values raise at declaration time.
    * Tier on EVERY operation (no default silent CE) — the declaration must
      state its tier explicitly so the CE guard can prove the CE surface
      against the registry without a hand re-audit of the tree.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "OperationDeclaration",
    "RequiredIdentity",
    "Tier",
    "OperationRegistryError",
    "operation",
    "registry",
    "OPERATION_ID_RE",
]


class OperationRegistryError(ValueError):
    """A declaration drifted from the grammar — fail at declaration time."""


class RequiredIdentity(str, Enum):
    """Who may invoke the operation (Rule 0, api-grammar §1–2)."""

    PERSON = "person"
    #: A person acting through a proxy (app) with a recorded delegation —
    #: the Q7 platform-admin delegation path for unattended work.
    PERSON_OR_DELEGATION = "person-or-delegation"
    #: Platform-internal service identity only; never a person-facing call.
    SERVICE = "service"


class Tier(str, Enum):
    """Edition boundary. CE builds simply do not contain ``paid`` ops."""

    CE = "ce"
    PAID = "paid"


#: ``app:domain.action`` — app is lowercase alnum/dash, domain lowercase
#: alnum (no underscores), action lowercase alnum + dots for sub-actions.
OPERATION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*:[a-z0-9]+\.[a-z0-9.]+$")


@dataclass(frozen=True)
class OperationDeclaration:
    """One declared operation. Immutable once registered."""

    op_id: str
    required_identity: RequiredIdentity
    tier: Tier
    audit_event: str
    scopes: Tuple[str, ...] = ()
    input_contract: Optional[Any] = None
    output_contract: Optional[Any] = None
    summary: str = ""
    #: Populated by the decorator when applied to a route function.
    bound_route: Optional[str] = field(default=None, repr=False)

    def catalogue_entry(self) -> Dict[str, Any]:
        """JSON-safe catalogue row. SHAPE ONLY — never secret values."""
        return {
            "id": self.op_id,
            "required_identity": self.required_identity.value,
            "tier": self.tier.value,
            "scopes": list(self.scopes),
            "audit_event": self.audit_event,
            "summary": self.summary,
            "input_contract": _contract_shape(self.input_contract),
            "output_contract": _contract_shape(self.output_contract),
        }


def _contract_shape(contract: Optional[Any]) -> Optional[Dict[str, Any]]:
    """Reduce a contract (pydantic model class or dict) to a shape hint.

    For pydantic v2 models we expose field names + types; for dicts we pass
    them through (they are schemas, never instances with values). Values are
    NEVER included — the review surface must not leak secrets.
    """
    if contract is None:
        return None
    if isinstance(contract, dict):
        return {"kind": "schema", "schema": contract}
    model_fields = getattr(contract, "model_fields", None)
    if model_fields is not None:  # pydantic v2 BaseModel subclass
        return {
            "kind": "model",
            "fields": {
                name: str(getattr(f, "annotation", ""))
                for name, f in model_fields.items()
            },
        }
    annotations = getattr(contract, "__annotations__", None)
    if annotations:  # dataclass / plain class
        return {
            "kind": "class",
            "fields": {name: str(ann) for name, ann in annotations.items()},
        }
    return {"kind": "unknown"}


@dataclass
class _Registry:
    """Process-local collector. Import-time registration, read-only after."""

    _ops: Dict[str, OperationDeclaration] = field(default_factory=dict)

    def register(self, decl: OperationDeclaration) -> None:
        if not OPERATION_ID_RE.match(decl.op_id):
            raise OperationRegistryError(
                f"operation id {decl.op_id!r} must match "
                f"<app>:<domain>.<action> (e.g. scarecrow:repo.add)"
            )
        if decl.op_id in self._ops:
            raise OperationRegistryError(
                f"duplicate operation id {decl.op_id!r} — the declaration "
                "is the single source of truth; two declarations for one id "
                "is a build failure"
            )
        if not decl.audit_event:
            raise OperationRegistryError(
                f"operation {decl.op_id!r} must name its audit event"
            )
        self._ops[decl.op_id] = decl

    def get(self, op_id: str) -> Optional[OperationDeclaration]:
        return self._ops.get(op_id)

    def all(self) -> Sequence[OperationDeclaration]:
        return tuple(self._ops.values())

    def catalogue(self) -> List[Dict[str, Any]]:
        return [d.catalogue_entry() for d in sorted(self._ops.values(), key=lambda d: d.op_id)]

    def ce_surface(self) -> Sequence[OperationDeclaration]:
        """The operations a CE build contains (tier == ce)."""
        return tuple(d for d in self._ops.values() if d.tier is Tier.CE)

    def __len__(self) -> int:
        return len(self._ops)


#: The one registry. Routers import ``operation`` (the decorator) and
#: ``registry`` (for the catalogue endpoint + guards).
registry = _Registry()


def operation(
    op_id: str,
    *,
    required_identity: RequiredIdentity,
    tier: Tier,
    audit_event: Optional[str] = None,
    scopes: Sequence[str] = (),
    input_contract: Optional[Any] = None,
    output_contract: Optional[Any] = None,
    summary: str = "",
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Declare an operation next to its route handler.

    ``audit_event`` defaults to ``op_id`` when omitted (the grammar wants an
    explicit event name; the default keeps the declaration one line shorter
    for the common case where they coincide).
    """
    decl = OperationDeclaration(
        op_id=op_id,
        required_identity=RequiredIdentity(required_identity),
        tier=Tier(tier),
        audit_event=audit_event or op_id,
        scopes=tuple(scopes),
        input_contract=input_contract,
        output_contract=output_contract,
        summary=summary,
    )

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        # frozen dataclass: bound_route is stamped after construction
        object.__setattr__(decl, "bound_route", f"{fn.__module__}.{fn.__qualname__}")
        registry.register(decl)
        return fn

    return decorator
