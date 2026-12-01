#!/usr/bin/env python3
"""RAG Export node (brand-character pipeline).

The authoritative NAMING / registration step of the RAG pipeline:

    RAG Builder  ->  RAG Export  ->  RAG Query

RAG Builder now just ingests a corpus and emits its RAW collection handle
(no name). RAG Export takes that handle, registers it in the per-tenant Named
Artifact registry BY NAME (POST /named-artifacts, type=rag), and re-emits a
named handle a RAG Query node can wire to (or resolve by the RAG_NAME dropdown).

Auth: reuses the worker-mediated node credential (mod_node_auth). A tenant-owned
node carries a run_task token, which /named-artifacts accepts (see the router's
require_named_artifact_tenant). The tenant is taken from the verified token
server-side — NEVER from the request body.

Config (env vars, set from the node-config panel's extra_variables):
  RAG_NAME        the human name to register this corpus under in the per-tenant
                  registry. This is the name a RAG Query node resolves to read
                  the corpus back. Defaults to the incoming handle's name/collection.
  DESCRIPTION     optional human description recorded on the registry entry.
  MODE            "append" (default) or "replace" — recorded on the registry
                  entry; a re-register with the same RAG_NAME upserts the ref
                  either way (the registry keeps one live row per name).

Input (a wired RAG Builder handle staged into /data/input):
  - /data/input/rag.json     -> {"name"?, "collection", "counts"?, "embedding_model"?}
  - or /data/input/result.json (back-compat alias) -> {"collection", ...}

Output:
  - /data/output/rag.json -> the NAMED RAG handle, wireable to a RAG Query node:
    {"name", "collection", "counts", "embedding_model"}
  - /data/output/result.json -> back-compat alias of the same handle.
"""
import json
import os
import pathlib
import sys

import requests

# worker-mediated-node-credentials: auth headers come from the shared helper.
from mod_node_auth import get_headers  # noqa: E402
import mod_node_auth  # noqa: E402

API_URL = os.environ.get("API_URL", "http://api:8000").rstrip("/")
IN = pathlib.Path("/data/input")
OUT = pathlib.Path("/data/output")
OUT.mkdir(parents=True, exist_ok=True)


def _sanitize_ns(name: str) -> str:
    """A safe collection/namespace slug from a friendly name."""
    keep = [c if (c.isalnum() or c in ("-", "_")) else "_" for c in (name or "").strip()]
    out = "".join(keep).strip("-_")
    return out or "default"


def _looks_like_handle(data):
    return isinstance(data, dict) and (data.get("collection") or data.get("name"))


def _read_handle():
    """Return the wired RAG Builder handle dict, or None.

    The parent RAG Builder emits its handle as rag.json (canonical) + result.json
    (back-compat). Those preferred names are tried first. But when the platform
    stages a single wired input it names it `/data/input/input_<node_kind><ext>`
    (e.g. input_rag_export.json), NOT rag.json — so also scan any other *.json in
    /data/input for a dict that looks like a handle. This makes RAG Export read
    the wired handle regardless of the staged filename (RAG Query survives the
    same staging via its RAG_NAME fallback; Export has no such fallback)."""
    # Preferred canonical names first.
    for fname in ("rag.json", "result.json"):
        f = IN / fname
        if f.is_file():
            try:
                data = json.loads(f.read_text())
                if _looks_like_handle(data):
                    return data
            except Exception:  # noqa: BLE001 — a bad handle just falls through
                pass
    # Fallback: any other JSON the platform staged under a different name.
    try:
        for f in sorted(IN.glob("*.json")):
            if f.name in ("rag.json", "result.json"):
                continue
            try:
                data = json.loads(f.read_text())
            except Exception:  # noqa: BLE001
                continue
            if _looks_like_handle(data):
                return data
    except Exception:  # noqa: BLE001 — best-effort scan
        pass
    return None


def main():
    handle = _read_handle()
    if not handle:
        print(
            "No RAG handle found in /data/input (expected rag.json/result.json "
            "from an upstream RAG Builder node).",
            file=sys.stderr,
        )
        sys.exit(1)

    collection = (handle.get("collection") or "").strip()
    if not collection:
        # Derive from the handle name as a last resort.
        collection = _sanitize_ns(handle.get("name") or "default")

    # RAG_NAME is the human name this Export step registers under. Fall back to
    # the incoming handle name, then the collection.
    rag_name = (
        (os.getenv("RAG_NAME") or "").strip()
        or (handle.get("name") or "").strip()
        or collection
    )
    description = (os.getenv("DESCRIPTION") or "").strip() or None
    mode = (os.getenv("MODE") or "append").strip().lower()
    if mode not in ("append", "replace"):
        mode = "append"

    counts = handle.get("counts") or {}
    embedding_model = (handle.get("embedding_model") or "").strip() or None

    if not (os.environ.get("MOD_TASK_TOKEN_URL") or os.environ.get("API_KEY")):
        print(
            "No API credential injected — this node must run inside a workflow.",
            file=sys.stderr,
        )
        sys.exit(2)

    # Register / update the named artifact so a RAG Query node (or the WB
    # dropdown) can resolve this corpus BY NAME. Tenant comes from the run
    # token server-side, never from the body.
    metadata = {}
    if counts:
        metadata.update(counts)
    if embedding_model:
        metadata["embedding_model"] = embedding_model
    metadata["mode"] = mode
    reg_body = {
        "type": "rag",
        "name": rag_name,
        "ref": collection,
        "description": description,
        "metadata": metadata,
    }
    r = requests.post(
        f"{API_URL}/v1/named-artifacts", json=reg_body,
        headers=get_headers(), timeout=60,
    )
    if r.status_code == 401:
        mod_node_auth.refresh()
        r = requests.post(
            f"{API_URL}/v1/named-artifacts", json=reg_body,
            headers=get_headers(), timeout=60,
        )
    r.raise_for_status()
    print(f"Registered named RAG '{rag_name}' -> collection '{collection}' (mode={mode}).")

    # Emit the NAMED RAG handle (wireable to a RAG Query node) + back-compat alias.
    out_handle = {
        "name": rag_name,
        "collection": collection,
        "counts": counts,
        "embedding_model": embedding_model,
    }
    (OUT / "rag.json").write_text(json.dumps(out_handle, indent=2))
    (OUT / "result.json").write_text(json.dumps(out_handle, indent=2))
    print(f"RAG Export: emitted named handle for '{rag_name}'.")


if __name__ == "__main__":
    main()
