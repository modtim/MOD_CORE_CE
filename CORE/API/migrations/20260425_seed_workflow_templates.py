"""P-wizard B — seed curated workflow templates.

Inserts 4 starter templates if not already present. Idempotent: matched
by (tenant_id IS NULL, name). Edit the seed list below and re-run with
--commit to update an existing template's graph or description.

A spec marked ``"paid_only": True`` is a paid-edition template: it stays in
this shared catalogue (paid installs seed it) but the CE seeders skip it —
see the Branch on Status spec. ``main()`` below honours the same gate.

Templates use **node names** (not ids) in `data.nodeDefinitionName`. The
clone endpoint resolves names → ids against the cloning user's visible
NodeDefinitions, so a template can be authored once and used by every
tenant whose library has matching nodes.

Every node also carries `data.node_kind` (the kind its NodeDefinition
declares): the orchestrator's root dispatch skips root nodes without one
and fails the run with "No root nodes had a node_kind", and the
definition backfill cannot heal bare `{"label": "Input"}` nodes (no
definition is named "Input"). Every referenced name is a real CE
keeplist node (`services/node-seed-keeplist.yaml`); the audit test is
`tests/test_shipped_workflow_templates_valid.py`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys


def _get_session():
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
    import database as _db  # type: ignore
    _db.initialize()
    SessionLocal = _db.SessionLocal
    return SessionLocal()


SEED_TEMPLATES = [
    {
        "name": "Hello — Pass-through",
        "description": "Smallest possible workflow. Sends an input image straight to the output. Use it to learn the canvas + run an end-to-end test.",
        "category": "Getting Started",
        "plan_required": "All plans",
        "preview_nodes": ["Image Input", "Return Assets Export"],
        "graph_json": {
            "nodes": [
                {"id": "input-1", "type": "input",
                 "position": {"x": 80, "y": 120},
                 "data": {"label": "Image Input",
                          "nodeDefinitionName": "Image Input",
                          "node_kind": "image_input"}},
                {"id": "output-1", "type": "output",
                 "position": {"x": 480, "y": 120},
                 "data": {"label": "Return Assets Export",
                          "nodeDefinitionName": "Return Assets Export",
                          "node_kind": "return_assets_export"}},
            ],
            "edges": [{"id": "e1", "source": "input-1", "target": "output-1"}],
        },
    },
    {
        "name": "Image Processing — Resize then Output",
        "description": "Reads an image, runs the Image Resize node, writes the result. Replace the resize node with any tenant image-processing node to adapt it.",
        "category": "Image Processing",
        "plan_required": "All plans",
        "preview_nodes": ["Image Input", "Image Resize", "Return Assets Export"],
        "graph_json": {
            "nodes": [
                {"id": "input-1", "type": "input",
                 "position": {"x": 80, "y": 120},
                 "data": {"label": "Image Input",
                          "nodeDefinitionName": "Image Input",
                          "node_kind": "image_input"}},
                {"id": "process-1", "type": "process",
                 "position": {"x": 320, "y": 120},
                 "data": {"label": "Image Resize",
                          "nodeDefinitionName": "Image Resize",
                          "node_kind": "image_resize"}},
                {"id": "output-1", "type": "output",
                 "position": {"x": 600, "y": 120},
                 "data": {"label": "Return Assets Export",
                          "nodeDefinitionName": "Return Assets Export",
                          "node_kind": "return_assets_export"}},
            ],
            "edges": [
                {"id": "e1", "source": "input-1", "target": "process-1"},
                {"id": "e2", "source": "process-1", "target": "output-1"},
            ],
        },
    },
    {
        # Renamed from "LLM Caption — Image to Text": no captioning /
        # image-to-text LLM node exists in the library (the old
        # "ImageCaption" reference could never clone). Image OCR is the
        # real CE keeplist node that reads text out of an image.
        "name": "Image OCR — Image to Text",
        "description": "Reads the text printed in an image with the Image OCR node and returns the recognized text. Replace the OCR node with a captioning node when your library has one.",
        "category": "Image Processing",
        "plan_required": "All plans",
        "preview_nodes": ["Image Input", "Image OCR", "Return Assets Export"],
        "graph_json": {
            "nodes": [
                {"id": "input-1", "type": "input",
                 "position": {"x": 80, "y": 120},
                 "data": {"label": "Image Input",
                          "nodeDefinitionName": "Image Input",
                          "node_kind": "image_input"}},
                {"id": "process-1", "type": "process",
                 "position": {"x": 320, "y": 120},
                 "data": {"label": "Image OCR",
                          "nodeDefinitionName": "Image OCR",
                          "node_kind": "ocr_text"}},
                {"id": "output-1", "type": "output",
                 "position": {"x": 600, "y": 120},
                 "data": {"label": "Return Assets Export",
                          "nodeDefinitionName": "Return Assets Export",
                          "node_kind": "return_assets_export"}},
            ],
            "edges": [
                {"id": "e1", "source": "input-1", "target": "process-1"},
                {"id": "e2", "source": "process-1", "target": "output-1"},
            ],
        },
    },
    {
        # PAID ONLY (clean-room REPORT-5 B1, 12-28): in CE the If/Else node
        # does not execute — with control_flow_primitives_enabled off
        # (default) the run fails with a misleading "Orphaned" error, and
        # even with the flag forced on via raw SQL both branch exports run
        # while ifelse-1 fails. The flag has no UI/API/doc to turn on, so
        # the template cannot run in CE. Kept in the shared catalogue for
        # paid installs; both CE seeders skip paid_only specs, and
        # 20261228b removes the unmodified curated row from existing CE
        # installs.
        "name": "Branch on Status — If/Else",
        "paid_only": True,
        "description": "Demonstrates the conditional control-flow node. Routes to one of two export nodes based on a JSON-Path predicate (data.control_flow). Requires the tenant's control_flow_primitives_enabled flag; replace the predicate to fit your data.",
        "category": "Logic & Control",
        "plan_required": "All plans",
        "preview_nodes": ["Text Input", "If/Else", "OK Branch", "Fail Branch"],
        "graph_json": {
            "nodes": [
                {"id": "input-1", "type": "input",
                 "position": {"x": 80, "y": 120},
                 "data": {"label": "Text Input",
                          "nodeDefinitionName": "Text Input",
                          "node_kind": "text_input"}},
                {"id": "ifelse-1", "type": "ifelse",
                 "position": {"x": 340, "y": 120},
                 "data": {"label": "If status==ok",
                          "node_kind": "conditional",
                          "control_flow": {"predicate": {
                              "op": "eq", "path": "$.status", "value": "ok"}}}},
                {"id": "output-ok", "type": "output",
                 "position": {"x": 620, "y": 60},
                 "data": {"label": "OK Branch",
                          "nodeDefinitionName": "Return Assets Export",
                          "node_kind": "return_assets_export"}},
                {"id": "output-fail", "type": "output",
                 "position": {"x": 620, "y": 200},
                 "data": {"label": "Fail Branch",
                          "nodeDefinitionName": "Return Assets Export",
                          "node_kind": "return_assets_export"}},
            ],
            "edges": [
                {"id": "e1", "source": "input-1", "target": "ifelse-1"},
                {"id": "e2", "source": "ifelse-1", "target": "output-ok",
                 "data": {"branch": "true"}},
                {"id": "e3", "source": "ifelse-1", "target": "output-fail",
                 "data": {"branch": "false"}},
            ],
        },
    },
]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--commit", action="store_true")
    args = ap.parse_args()

    session = _get_session()
    import models  # type: ignore

    # CE gate, same rule as services/workflow_templates_service._is_available:
    # paid_only specs (Branch on Status) are never seeded in CE.
    from utils.paid_import import is_ce_edition
    ce_edition = is_ce_edition()

    upserts, inserts = 0, 0
    for spec in SEED_TEMPLATES:
        if ce_edition and spec.get("paid_only"):
            print(f"SKIP   '{spec['name']}' (paid_only — not seeded in CE)")
            continue
        existing = session.query(models.WorkflowTemplate).filter(
            models.WorkflowTemplate.name == spec["name"],
            models.WorkflowTemplate.tenant_id.is_(None),
        ).first()
        if existing:
            print(f"{'WRITE' if args.commit else 'DRY  '}  update '{spec['name']}'")
            if args.commit:
                existing.description = spec["description"]
                existing.category = spec["category"]
                existing.plan_required = spec["plan_required"]
                existing.preview_nodes = spec["preview_nodes"]
                existing.graph_json = spec["graph_json"]
                existing.is_curated = True
                session.add(existing)
            upserts += 1
        else:
            print(f"{'WRITE' if args.commit else 'DRY  '}  insert '{spec['name']}'")
            if args.commit:
                session.add(models.WorkflowTemplate(
                    tenant_id=None,
                    name=spec["name"],
                    description=spec["description"],
                    category=spec["category"],
                    plan_required=spec["plan_required"],
                    preview_nodes=spec["preview_nodes"],
                    graph_json=spec["graph_json"],
                    is_curated=True,
                ))
            inserts += 1

    if args.commit:
        session.commit()
        print(f"Applied. inserted={inserts} updated={upserts}")
    else:
        print(f"(dry run) would insert={inserts} update={upserts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
