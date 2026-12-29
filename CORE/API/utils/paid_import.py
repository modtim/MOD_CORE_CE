"""GT.D4b — call-time imports of Paid modules that are absent in the CE carve.

open-core/build_public_repo.py drops the Paid modules from the CE tree, so a
function-level `from services.noah import ...` raises ImportError at request
time on CE. Two shapes cover every site:

  * optional_paid("services.egress_meter") -> module | None
      For side effects (metering, fleet helpers). On CE the caller
      skips the work.
  * require_paid("services.noah", "NOAH idle-worker harvest") -> module
      For a user-facing Paid feature. On CE it raises HTTP 402 with a
      "This feature" detail, so the client shows the upgrade path, not a 500.

Only a missing module (or a missing Paid submodule) counts as "absent". An
ImportError raised *inside* a present Paid module is a real bug and is
re-raised.
"""
from __future__ import annotations

import importlib
from types import ModuleType
from typing import Optional

from fastapi import HTTPException
import importlib.util
import os
import sys


# ---------------------------------------------------------------------------
# FX.162.p1 (owner Q157: MOD CE must not do anything with compliance) — the
# ONE edition predicate. "paid tree present" == the paid sentinel MARKER
# module services/edition_sentinel.py is importable in this image (open-core/manifest.yaml
# denies CORE/API/services/edition_sentinel.py wholesale, so the CE carve strips
# it). CUT-A2 (post-ce-launch L160) decoupled the sentinel from services/wizard_ml:
# wizard_ml is a paid FEATURE package that moves through the manifest (api_allow
# rows, deny_exceptions, future re-scopes), and a feature that ever shipped in
# CE would silently flip every edition gate to paid. The marker module's only
# job is to mark the tree, so it cannot be re-scoped without an owner decision.
# FX.162.p1 (owner Q157: MOD CE must not do anything with compliance) history:
# main.py's /v1/platform/features edition line, node_scanner._is_ce_edition and
# compliance_environments all consult this helper; every edition check goes
# through here.
# ---------------------------------------------------------------------------
PAID_SENTINEL_MODULE = "services.edition_sentinel"
# IMPL-CE-NOPAID-5-2 D2 (owner-accepted 11-15): a SECOND sentinel. A paid image
# built from the CE core tag plus the paid add-on (CORE/API/paid_addon/) carries
# services.paid_entitlements even where services.wizard_ml is not present, so
# either module being findable means "paid tree". No env var, no setting.
PAID_ADDON_SENTINEL_MODULE = "services.paid_entitlements"


def _module_findable(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, ModuleNotFoundError):
        return False


def is_paid_tree() -> bool:
    """True iff this image carries the paid (Pro/SaaS) tree.

    Same technique as WS2.3/scheduler._module_available: the CE carve strips
    whole modules out of the tree, so the paid sentinel packages' absence is
    the CE signal. Either sentinel (PAID_SENTINEL_MODULE or
    PAID_ADDON_SENTINEL_MODULE) being findable marks a paid tree. find_spec
    only: nothing is imported. A poisoned (sys.modules[name] = None) entry —
    how the CE tripwire tests simulate the carve — counts as absent too.
    """
    return _module_findable(PAID_SENTINEL_MODULE) or _module_findable(
        PAID_ADDON_SENTINEL_MODULE
    )


def edition_test_override() -> Optional[bool]:
    """The ``MOD_CE_EDITION`` override, honoured ONLY inside a pytest process.

    Tests force the CE / paid branch with it instead of faking module absence.
    Outside pytest it is ignored, so an operator (or anyone who can set an
    environment variable) cannot flip an edition gate: ``pytest`` is never
    imported by the running API. Returns None when there is no override to apply.
    """
    if "pytest" not in sys.modules:
        return None
    raw = os.getenv("MOD_CE_EDITION")
    if raw is None:
        return None
    return raw.strip().lower() in ("1", "true", "yes", "on")


def is_ce_edition() -> bool:
    """True iff running the CE (open-source) carve.

    Inferred from the sentinel module's presence. ``MOD_CE_EDITION`` can force
    the answer, but only under pytest (see ``edition_test_override``); it is
    not a behaviour tunable.
    """
    override = edition_test_override()
    if override is not None:
        return override
    return not is_paid_tree()


def edition() -> str:
    """``"ce"`` or ``"pro"`` for this install (saas is decided by the caller)."""
    return "ce" if is_ce_edition() else "pro"


def _is_absent(exc: ImportError, module_name: str) -> bool:
    missing = getattr(exc, "name", None) or ""
    return bool(missing) and (module_name == missing or module_name.startswith(missing + "."))


def missing_module_absent(exc: BaseException, module_name: str) -> bool:
    """True iff `exc` is an ImportError AND `module_name` itself is not
    findable in this install (the CE carve dropped the file).

    `exc.name` cannot decide this for ``from <pkg> import <submodule>``:
    CPython reports ``name='services'`` (the package), not the missing
    submodule, so endswith()/``_is_absent`` checks on ``exc.name`` never
    match and a correctly-degraded CE import fell through to a WARNING
    (task_output_scan, REPORT-5 D11). Asking find_spec about the target
    instead distinguishes "this edition does not ship the module" (DEBUG,
    skip) from "the module ships but one of its own imports is broken"
    (find_spec succeeds -> WARNING, a real bug). A poisoned
    ``sys.modules[name] = None`` entry (the CE-view tests) counts absent.
    """
    if not isinstance(exc, ImportError):
        return False
    try:
        return importlib.util.find_spec(module_name) is None
    except (ImportError, ValueError, ModuleNotFoundError):
        return True


# ---------------------------------------------------------------------------
# Absent-optional-module logging (CE noise, clean-room-1227 REPORT-6).
#
# A fresh CE install denylists ~100 paid/compliance router modules; importing
# each one in a try/except and logging WARNING produced ~1590 WARNINGs in the
# first five minutes (15 uvicorn workers x ~106). Absence is the *expected*
# CE state, not a problem. The quiet path therefore logs DEBUG per absent
# module and accumulates the names so `flush_optional_absent_summary` can emit
# ONE INFO summary per process. A module that ships but fails to import keeps
# its WARNING -- callers must gate on `missing_module_absent` (find_spec on
# the target), never on exc.name.
# ---------------------------------------------------------------------------
import logging as _logging

_optional_absent_modules: set = set()
_optional_absent_summary_logged = False


def note_optional_absent(module_name: str, *, log=None) -> None:
    """Record an optional module absent in this edition (DEBUG, deduped).

    Used for `optional_paid(...) is None` sites, where None already proves
    absence (optional_paid re-raises any real import failure).
    """
    logger = log or _logging.getLogger(__name__)
    if module_name in _optional_absent_modules:
        logger.debug("optional module %s not in this edition (already noted)",
                     module_name)
        return
    _optional_absent_modules.add(module_name)
    logger.debug("optional module %s not in this edition", module_name)


def log_optional_absent(exc: BaseException, module_name: str, *, log) -> bool:
    """Quiet-absence gate for try/except import sites.

    Returns True (and DEBUG-logs + records) iff `exc` is the absence of
    `module_name` itself -- the CE carve dropped the file. Returns False for
    a shipped module whose own imports failed, so the caller keeps its
    WARNING: that is a real bug, not an edition difference.
    """
    if missing_module_absent(exc, module_name):
        note_optional_absent(module_name, log=log)
        return True
    return False


def flush_optional_absent_summary(log=None) -> None:
    """Emit the single per-process INFO summary of absent optional modules."""
    global _optional_absent_summary_logged
    if not _optional_absent_modules or _optional_absent_summary_logged:
        return
    _optional_absent_summary_logged = True
    logger = log or _logging.getLogger(__name__)
    logger.info("%d optional routers/modules not in this edition: %s",
                len(_optional_absent_modules),
                ", ".join(sorted(_optional_absent_modules)))


def reset_optional_absent_registry() -> None:
    """Clear the absent-module registry (tests only)."""
    global _optional_absent_summary_logged
    _optional_absent_modules.clear()
    _optional_absent_summary_logged = False


def optional_paid(module_name: str) -> Optional[ModuleType]:
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        if _is_absent(exc, module_name):
            return None
        raise


def require_paid(module_name: str, feature: str) -> ModuleType:
    mod = optional_paid(module_name)
    if mod is None:
        raise HTTPException(
            status_code=402,
            detail=f"Not part of this edition: {feature}.",
        )
    return mod


# First-party top-level packages that open-core/manifest.yaml carves paid
# submodules out of. An ImportError whose missing name does NOT start with one
# of these is a third-party dependency problem (a broken deploy), never an
# edition carve — must not be swallowed as "feature unavailable".
_FIRST_PARTY_PREFIXES = (
    "services.", "routers.", "crud.", "utils.", "node_builder.",
    "node_definitions_domains.", "middleware.", "scim.", "scheduler.",
)


def classify_missing_import(exc: BaseException) -> Optional[str]:
    """Return the missing dotted module name if `exc` (an ImportError /
    ModuleNotFoundError raised anywhere in the app) should be treated as
    "this edition doesn't ship that module" — else None.

    Three conditions, all required (mirrors `_is_absent` + `is_paid_tree`):
      1. This is a CE build (`is_ce_edition()`). On a paid build nothing is
         legitimately missing, so never reclassify there — an ImportError on
         paid is always a real bug.
      2. `exc.name` is set and starts with one of `_FIRST_PARTY_PREFIXES` —
         i.e. it's one of OUR modules under a dir the CE carve prunes, not an
         unrelated third-party pip package.
      3. `importlib.util.find_spec(name)` is None — genuinely absent from this
         install (not e.g. a transient/partial import), same check
         `is_paid_tree()` uses for the sentinel.
    """
    if not is_ce_edition():
        return None
    missing = getattr(exc, "name", None) or ""
    if not missing or not missing.startswith(_FIRST_PARTY_PREFIXES):
        return None
    try:
        if importlib.util.find_spec(missing) is not None:
            return None
    except (ImportError, ValueError, ModuleNotFoundError):
        pass  # find_spec itself failing to resolve it still counts as absent
    return missing
