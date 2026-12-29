#!/usr/bin/env python3
"""Corrective: remove the 'Branch on Status — If/Else' template from CE.

Clean-room evidence (~/lane-iso/results/clean-room-1227/REPORT-5.md, B1):
the shipped starter template cannot run in CE. With the
`control_flow_primitives_enabled` flag off (the default) a run fails
with a misleading "Orphaned" error on the If/Else node; the flag has no
UI, API or doc to turn it on; and even with the flag forced on via raw
SQL the If/Else node does not execute (both branch exports run while
`ifelse-1` fails). Owner decision 12-28: remove it from the CE starter
set; keep it for paid installs (the seed catalogue marks it
`"paid_only": True`, and both CE seeders skip it).

What it does (idempotent, CE only, curated rows only):
  * no-ops entirely on a paid tree — the edition probe is
    `utils.paid_import.is_ce_edition()` (the one edition predicate;
    sentinel-module presence, `MOD_CE_EDITION` override only under pytest),
    the same helper `services/workflow_templates_service`'s CE gate
    delegates to via `services.node_scanner._is_ce_edition`. Other
    migrations do not branch on edition (they are edition-neutral schema
    steps); this one must, because paid installs keep the template.
  * finds the curated row (`tenant_id IS NULL`, `is_curated`) named
    "Branch on Status — If/Else" and deletes it ONLY when it is still
    exactly the unmodified seeded row: description, category,
    plan_required, preview_nodes and graph_json all equal the catalogue
    spec. An admin-edited row is left untouched (it may have been fixed
    or deliberately kept), as is any tenant-private row.
  * never touches saved workflow rows: a copy cloned from the template
    by a person is that person's work, not the seeded catalogue row.

Runs after `20261228a_fix_shipped_workflow_templates.py` in the
filename-sorted chain, so on a fresh CE install that step may (re)insert
the row from the shared catalogue and this step then removes it. The CE
boot seeder never re-adds it afterwards (paid_only gate). Dry-run by
default; pass --commit to apply (mod_migrate appends it).
"""
from __future__ import annotations

import argparse
import copy
import os
import sys

BRANCH_NAME = "Branch on Status — If/Else"


def _get_session():
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import database as _db  # type: ignore
    _db.initialize()
    return _db.SessionLocal()


def _is_ce_edition() -> bool:
    """True on a CE install (see module docstring)."""
    from utils.paid_import import is_ce_edition  # type: ignore
    return is_ce_edition()


def _load_branch_spec():
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import importlib
    for spec in importlib.import_module(
        "migrations.20260425_seed_workflow_templates").SEED_TEMPLATES:
        if spec.get("name") == BRANCH_NAME:
            return spec
    return None


def _is_unmodified_seeded(row, spec: dict) -> bool:
    """True iff *row* is byte-for-byte the seeded catalogue row for *spec*.

    Any field an admin changed (description, category, plan_required,
    preview_nodes, graph_json) or a non-curated row fails this check and
    the row is kept — only the pristine seeded row is removed.
    """
    if row is None or spec is None:
        return False
    if not getattr(row, "is_curated", False):
        return False
    return (
        row.description == spec.get("description")
        and row.category == spec.get("category")
        and row.plan_required == spec.get("plan_required")
        and copy.deepcopy(row.preview_nodes) == spec.get("preview_nodes")
        and copy.deepcopy(row.graph_json) == spec.get("graph_json")
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--commit", action="store_true")
    args = ap.parse_args()

    if not _is_ce_edition():
        print("SKIP  paid edition — 'Branch on Status — If/Else' stays")
        return 0

    import models  # type: ignore

    session = _get_session()
    spec = _load_branch_spec()
    if spec is None:
        print(f"SKIP  no catalogue spec named '{BRANCH_NAME}' — nothing to remove")
        return 0

    row = session.query(models.WorkflowTemplate).filter(
        models.WorkflowTemplate.name == BRANCH_NAME,
        models.WorkflowTemplate.tenant_id.is_(None),
    ).first()
    if row is None:
        print(f"OK    no curated '{BRANCH_NAME}' row present — nothing to remove")
        return 0
    if not _is_unmodified_seeded(row, spec):
        print(f"KEEP  curated '{BRANCH_NAME}' row differs from the seeded "
              "catalogue (admin-edited) — leaving it untouched")
        return 0

    print(f"{'WRITE' if args.commit else 'DRY  '}  delete curated '{BRANCH_NAME}' "
          "(unmodified seeded row; CE only)")
    if args.commit:
        session.delete(row)
        session.commit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
