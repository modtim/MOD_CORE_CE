#!/usr/bin/env python3
"""Corrective: fix the 4 shipped curated workflow templates (clean-room D3).

The 2026-04-25 seed shipped bare `{"label": "Input"}` roots with no
`data.node_kind` (runs fail: "No root nodes had a node_kind"), a
`nodeDefinitionName: "Resize"` that does not exist (real node:
"Image Resize" — clone 422s), and an "ImageCaption" reference for a node that
does not exist anywhere. `migrations/20260425_seed_workflow_templates.py`
now carries the fixed catalogue, but `tools/mod_migrate.py` never re-runs
an applied step whose checksum changed (release_steps guard), and the CE
boot seeder is insert-only — so existing installs keep the broken rows
until a new step like this one applies the fixed catalogue.

What it does (idempotent, curated `tenant_id IS NULL` rows only):
  * for each spec in the fixed catalogue, find the row by its new name;
    if absent, look for the pre-rename name ("LLM Caption — Image to
    Text" -> "Image OCR — Image to Text") and rename that row;
  * update description/category/plan_required/preview_nodes/graph_json
    ONLY when the stored graph still carries a broken marker (a node
    without `data.node_kind`, without `nodeDefinitionName`, or naming
    "Resize"/"ImageCaption") — an admin-fixed or admin-edited row is
    left untouched;
  * insert any spec that has no row at all.

Dry-run by default; pass --commit to apply (mod_migrate appends it).
"""
from __future__ import annotations

import argparse
import copy
import os
import sys

# Pre-rename names -> current catalogue names (see the comment on the
# OCR spec in 20260425_seed_workflow_templates.py).
RENAMES = {
    "LLM Caption — Image to Text": "Image OCR — Image to Text",
}

_BROKEN_REF_NAMES = {"Resize", "ImageCaption"}
_CONTROL_FLOW_KINDS = {"conditional", "fan_out_over_list", "retry_with_params"}


def _get_session():
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import database as _db  # type: ignore
    _db.initialize()
    return _db.SessionLocal()


def _load_specs():
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    # Module name starts with a digit — import via importlib, as
    # services/workflow_templates_service.py does.
    import importlib
    return importlib.import_module(
        "migrations.20260425_seed_workflow_templates").SEED_TEMPLATES


def _is_broken(graph_json) -> bool:
    """True when a stored graph still has the shipped defects."""
    nodes = (graph_json or {}).get("nodes") or []
    if not nodes:
        return True
    for node in nodes:
        data = node.get("data") or {}
        if not data.get("node_kind"):
            return True
        # Control-flow nodes (services/control_flow.py) are virtual: marked
        # by node_kind + data.control_flow, no NodeDefinition.
        if data.get("node_kind") in _CONTROL_FLOW_KINDS:
            continue
        ref = data.get("nodeDefinitionName")
        if not ref or ref in _BROKEN_REF_NAMES:
            return True
    return False


def _find_curated(session, name):
    import models  # type: ignore
    return session.query(models.WorkflowTemplate).filter(
        models.WorkflowTemplate.name == name,
        models.WorkflowTemplate.tenant_id.is_(None),
    ).first()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--commit", action="store_true")
    args = ap.parse_args()

    import models  # type: ignore

    session = _get_session()
    updated = inserted = skipped = 0
    for spec in _load_specs():
        row = _find_curated(session, spec["name"])
        renamed_from = None
        if row is None:
            for old_name, new_name in RENAMES.items():
                if new_name == spec["name"]:
                    row = _find_curated(session, old_name)
                    renamed_from = old_name
                    break
        if row is None:
            print(f"{'WRITE' if args.commit else 'DRY  '}  insert '{spec['name']}'")
            if args.commit:
                session.add(models.WorkflowTemplate(
                    tenant_id=None, name=spec["name"],
                    description=spec["description"], category=spec["category"],
                    plan_required=spec["plan_required"],
                    preview_nodes=copy.deepcopy(spec["preview_nodes"]),
                    graph_json=copy.deepcopy(spec["graph_json"]),
                    is_curated=True))
            inserted += 1
            continue
        if not _is_broken(row.graph_json):
            print(f"skip  '{spec['name']}' (already fixed / admin-edited)")
            skipped += 1
            continue
        print(f"{'WRITE' if args.commit else 'DRY  '}  fix '{spec['name']}'"
              + (f" (renamed from '{renamed_from}')" if renamed_from else ""))
        if args.commit:
            if renamed_from:
                row.name = spec["name"]
            row.description = spec["description"]
            row.category = spec["category"]
            row.plan_required = spec["plan_required"]
            row.preview_nodes = copy.deepcopy(spec["preview_nodes"])
            row.graph_json = copy.deepcopy(spec["graph_json"])
            row.is_curated = True
            session.add(row)
        updated += 1

    if args.commit:
        session.commit()
        print(f"Applied. inserted={inserted} fixed={updated} skipped={skipped}")
    else:
        print(f"(dry run) would insert={inserted} fix={updated} skip={skipped}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
