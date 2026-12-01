#!/usr/bin/env python3
"""RAG Input node (brand-character pipeline).

A SOURCE / input node — like Image Input, but instead of a file upload it lets a
user PICK a previously-built RAG / knowledge base from the per-tenant Named
Artifact registry and emits a wireable RAG handle. This is the graph-native way
to feed a built KB into a downstream node (e.g. wire the brand-guide KB into a
Brand VLM Critique node so the critique can cite the guide).

    RAG Input  ->  Brand VLM Critique   (or any rag-consuming node)

It emits the SAME rag.json handle shape that RAG Builder emits, so it connects to
a consumer's `rag` input port and pairs identically:

    /data/output/rag.json -> {"name", "collection", "ref"}

`collection` is the vector-store namespace the consumer queries via
POST /v1/cyclone/vector/query.

Config (env, from the node-config panel):
  RAG_NAME   the registry name of the RAG/KB to load. In the WorkflowBuilder this
             is a `named_ref`/`rag` dropdown listing the tenant's built KBs
             (GET /named-artifacts?type=rag). Free text is also accepted.

Auth: worker-mediated node credentials (mod_node_auth).
"""
import json
import os
import pathlib
import sys

import requests

from mod_node_auth import get_headers  # noqa: E402
import mod_node_auth  # noqa: E402

API_URL = os.environ.get("API_URL", "http://api:8000").rstrip("/")
OUT = pathlib.Path("/data/output")
OUT.mkdir(parents=True, exist_ok=True)


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _fetch_rag_rows():
    """GET the tenant's registered RAG artifacts. Returns a list of dicts
    [{name, type, ref, description, metadata, ...}] or raises."""
    def _do():
        return requests.get(
            f"{API_URL}/v1/named-artifacts",
            params={"type": "rag"},
            headers=get_headers(),
            timeout=30,
        )

    r = _do()
    if r.status_code == 401:
        mod_node_auth.refresh()
        r = _do()
    r.raise_for_status()
    rows = r.json()
    return rows if isinstance(rows, list) else []


def main() -> int:
    name = (os.environ.get("RAG_NAME") or "").strip()
    if not name:
        log("ERROR: RAG_NAME is required — pick a built RAG/KB in the node config.")
        return 2

    try:
        rows = _fetch_rag_rows()
    except Exception as e:  # noqa: BLE001
        log(f"ERROR: could not list RAGs from the registry: {e}")
        return 1

    match = next((row for row in rows if (row.get("name") or "") == name), None)
    if match is None:
        available = ", ".join(sorted((row.get("name") or "") for row in rows)) or "(none)"
        log(f"ERROR: RAG {name!r} not found in the registry. Available: {available}")
        return 1

    ref = (match.get("ref") or "").strip()
    if not ref:
        log(f"ERROR: RAG {name!r} has no resolvable collection in the registry.")
        return 1

    meta = match.get("metadata") or {}
    handle = {
        "name": name,
        # RAG consumers read `.collection`; keep `ref` too for symmetry.
        "collection": ref,
        "ref": ref,
    }
    # Carry a negative/avoid collection through when the registry recorded one.
    if isinstance(meta, dict) and meta.get("negative_collection"):
        handle["negative_collection"] = meta["negative_collection"]

    (OUT / "rag.json").write_text(json.dumps(handle))
    log(f"RAG Input -> {name!r} (collection={ref}) emitted as rag.json handle.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
