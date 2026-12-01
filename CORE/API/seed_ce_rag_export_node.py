"""Seed the RAG Export node in the CE edition (V112-CE-RAG-NODES-1130).

Owner owner 11-30: the two RAG nodes come into CE (RAG Input + RAG Export); the
LoRA pair (LoRA Input / LoRA Export) stays out. RAG Input ships as a
CORE/Metadata/system definition file (the node scan seeds it, keeplist-gated),
but RAG Export has NO metadata file: its row is created by the paid
export-pipeline seeder (seed_export_pipeline_nodes module), which the CE
manifest DENIES (it also
seeds LoRA Export, and the LoRA pipeline - SDXL Character LoRA Train, the
lora-input/loraexport images - stays paid). So CE had no way to create the
RAG Export row at all.

This module is the CE-only replacement for that denied seeder: it seeds ONLY
the RAG Export node, never LoRA Export, and never imports the denied module.
The node data below is the RAG Export entry of seed_export_pipeline_nodes.py
carried over verbatim (same name, node_kind, schemas, description, timeout) so
CE and paid describe one identical node; only the tenant scoping differs:

  paid: tenant_id = BRAND_STACKS_TENANT_ID (the brand pipeline tenant), because
        the sibling brand nodes are tenant-1-owned.
  CE:   tenant_id = node_scanner.default_tenant_id() - the single CE tenant the
        scan already uses for every keep-listed node (open-core/
        node-seed-keeplist.yaml). CE has no curation endpoint at all, so a
        tenant-scoped row is the only visible path (same posture as
        services/node_scanner.py's WS2.7 CE exception).

Idempotent by (name, tenant_id); an existing row is left alone. Fail-safe:
main.py's startup wrapper logs and never raises, so boot always continues.
"""
from sqlalchemy.orm import Session

from models import NodeDefinition, Tenant
from utils.registries import platform_image

RAG_EXPORT_NODE = {
    "name": "RAG Export",
    "description": (
        "Name and publish a built RAG corpus so a RAG Query node can find it. "
        "Wire a RAG Builder's output into this node, give the corpus a name "
        "(RAG_NAME), and it registers the corpus in your workspace's Named "
        "Artifact registry and emits a named handle. Chain: RAG Builder -> "
        "RAG Export -> RAG Query."
    ),
    # Palette group: the Export group, next to Return Assets / Unity / Unreal
    # Export (their Metadata files carry category = "Export"; the scanner stores
    # category in NodeDefinition.type). Tim's hand-test 11-30: under "RAG" it was
    # not found. Paid's seed_export_pipeline_nodes keeps its own "RAG" value.
    "type": "Export",
    "executable_path": platform_image("ragexport:latest"),
    "process_type": "CPU",
    "node_kind": "rag_export",
    "batch_mode": "single",
    "input_schema": {"rag_export": {"type": "rag"}},
    "output_schema": {"file_mode": "single", "output_type": "NONE",
                      "output_variables": "NONE"},
    "configuration_schema": {
        "extra_variables": {
            "RAG_NAME": {
                "type": "string",
                "default": "",
                "description": (
                    "Name to register this corpus under in your workspace's "
                    "Named Artifact registry. A RAG Query node resolves this "
                    "name to read the corpus back. Defaults to the incoming "
                    "handle's name/collection."
                ),
            },
            "DESCRIPTION": {
                "type": "string",
                "default": "",
                "description": "Optional human description recorded on the registry entry.",
            },
            "MODE": {
                "enum": ["append", "replace"],
                "type": "string",
                "default": "append",
                "description": (
                    "Recorded on the registry entry; re-registering the same "
                    "RAG_NAME upserts the ref either way (one live row per name)."
                ),
            },
        }
    },
    "accepted_formats": None,
    "cost_in_credits": 0,
    "container_timeout": 300,
}


def seed_ce_rag_export_node(db: Session) -> int:
    """Register the CE RAG Export node. Returns 1 if created, 0 if it exists
    (an existing row only has its group moved to Export).

    No-op when the CE default tenant row does not exist yet (NodeDefinition.tenant_id
    is a foreign key to the Tenant row). Never touches the LoRA pair.
    """
    from services.node_scanner import default_tenant_id

    tenant_id = default_tenant_id()
    if db.query(Tenant).filter(Tenant.id == tenant_id).first() is None:
        return 0
    existing = db.query(NodeDefinition).filter(
        NodeDefinition.name == RAG_EXPORT_NODE["name"],
        NodeDefinition.tenant_id == tenant_id,
    ).first()
    if existing is not None:
        # Idempotent group heal for installs seeded before 11-30 (group "RAG"):
        # move the row into the Export group; touch nothing else.
        if existing.type != RAG_EXPORT_NODE["type"]:
            existing.type = RAG_EXPORT_NODE["type"]
            db.commit()
        return 0
    db.add(NodeDefinition(
        name=RAG_EXPORT_NODE["name"],
        tenant_id=tenant_id,
        user_id=None,  # tenant-shared - visible in the tenant's palette
        description=RAG_EXPORT_NODE["description"],
        type=RAG_EXPORT_NODE["type"],
        executable_path=RAG_EXPORT_NODE["executable_path"],
        process_type=RAG_EXPORT_NODE["process_type"],
        node_kind=RAG_EXPORT_NODE["node_kind"],
        batch_mode=RAG_EXPORT_NODE["batch_mode"],
        input_schema=RAG_EXPORT_NODE["input_schema"],
        output_schema=RAG_EXPORT_NODE["output_schema"],
        configuration_schema=RAG_EXPORT_NODE["configuration_schema"],
        accepted_formats=RAG_EXPORT_NODE["accepted_formats"],
        cost_in_credits=RAG_EXPORT_NODE["cost_in_credits"],
        container_timeout=RAG_EXPORT_NODE["container_timeout"],
        node_role="user",
        ce_included=True,
    ))
    db.commit()
    return 1
