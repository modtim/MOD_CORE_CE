"""APP-HANDOFF-CONSENT 113 [V:1.1.3] - plain-language consent summary for an
app bundle (POST /v1/apps/{app_id}/install-bundle).

The summary lists, for ONE bundle version: every node image with its digest,
the outbound hosts each node asks for, the capabilities the app holds, the
workflows the bundle installs, the folders the app can touch and every webhook
target found in the workflow graphs. ``consent_hash`` is the sha256 of the
canonical (sorted-key, compact) JSON of that summary. It is STATELESS: nothing
is stored; a real install recomputes the summary from the same inputs and
accepts the call only when the supplied hash equals the recomputed one. A
changed bundle (different graph, node image, digest, egress, capability, folder
or webhook) therefore needs a new consent.

Pure read: no writes, no commits. Shared code (ships to paid).
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from services import workflow_upsert

CONSENT_REQUIRED_CODE = "consent_required"
CONSENT_STALE_CODE = "consent_stale"
CONSENT_REQUIRED_MSG = (
    "This app bundle has not been approved yet. Run the install with "
    "dry_run=true, read the consent summary, and send its consent_hash "
    "to approve exactly this bundle.")
CONSENT_STALE_MSG = (
    "This app bundle changed since it was approved. Run the install with "
    "dry_run=true again, read the new consent summary, and send the new "
    "consent_hash.")

_WEBHOOK_KEY_HINTS = ("webhook", "callback_url", "callback", "notify_url")
_FOLDER_KEYS = ("folder_id", "folder_ids", "source_folder_id", "target_folder_id",
                "output_folder_id", "input_folder_id")


# Review m4: also classify by VALUE shape so a renamed key cannot hide a target.
_URL_RE = re.compile(r"^[a-z][a-z0-9+.\-]{1,15}://\S+$", re.IGNORECASE)
_FOLDER_VALUE_RE = re.compile(r"^folders?[:/]\s*(\S+)$|/folders?/(\d+)\b",
                              re.IGNORECASE)


def _classify_value(v: str, found_hooks: set, found_folders: set) -> None:
    t = v.strip()
    if not t:
        return
    m = _FOLDER_VALUE_RE.search(t)
    if m:
        found_folders.add((m.group(1) or m.group(2)).strip())
    if _URL_RE.match(t):
        found_hooks.add(t)


def _walk(obj: Any, found_hooks: set, found_folders: set) -> None:
    if isinstance(obj, str):
        _classify_value(obj, found_hooks, found_folders)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            lk = str(k).lower()
            if isinstance(v, str) and v.strip() and any(
                    h in lk for h in _WEBHOOK_KEY_HINTS):
                found_hooks.add(v.strip())
            if lk in _FOLDER_KEYS:
                for item in (v if isinstance(v, list) else [v]):
                    if isinstance(item, (int, str)) and str(item).strip():
                        found_folders.add(str(item).strip())
            _walk(v, found_hooks, found_folders)
    elif isinstance(obj, list):
        for v in obj:
            _walk(v, found_hooks, found_folders)


def _node_row(db: Session, tenant_id: int, kind: str, cache: dict):
    if "rows" not in cache:
        import crud.workflows_domains_shared as crud
        cache["rows"] = list(crud.get_node_definitions_for_tenant(db, tenant_id))
    cands = [n for n in cache["rows"] if n.node_kind == kind]
    cands.sort(key=lambda n: (n.tenant_id is None, int(n.id or 0)))
    return cands[0] if cands else None


def _egress(raw) -> List[str]:
    if isinstance(raw, list):
        return sorted({str(h) for h in raw if str(h).strip()})
    return []


def build_summary(db: Session, *, tenant_id: int, app, req) -> Dict[str, Any]:
    """Canonical consent summary of ``req`` for ``app`` (structured dict)."""
    from services.app_key_scope import APP_CAPABILITY_NAMES, app_capability_enabled
    from services import app_bundle_install
    cache: dict = {}
    nodes = []
    for kind in sorted(app_bundle_install._all_node_kinds(req)):
        row = _node_row(db, tenant_id, kind, cache)
        nodes.append({
            "kind": kind,
            "image": (row.executable_path if row is not None else None),
            "image_digest": (row.image_digest if row is not None else None),
            "egress": (_egress(row.allowed_egress) if row is not None else []),
        })
    hooks: set = set()
    folders: set = {str(f) for f in (app.allowed_folder_ids or [])}
    workflows = []
    for w in sorted(req.workflows, key=lambda x: x.slug):
        _walk(w.graph_json, hooks, folders)
        workflows.append({"slug": w.slug, "name": w.name,
                          "description": w.description,
                          "required_nodes": sorted(set(w.required_nodes)),
                          "graph_hash": workflow_upsert.graph_hash(w.graph_json)})
    return {
        "app_id": int(app.id),
        "nodes": nodes,
        "capabilities": sorted(
            n for n in APP_CAPABILITY_NAMES if app_capability_enabled(app, n)),
        "bundle_flows": workflows,
        "folders": sorted(folders),
        "webhooks": sorted(hooks),
    }


def consent_hash(summary: Dict[str, Any]) -> str:
    canon = json.dumps(summary, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=True)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def plain_language(summary: Dict[str, Any]) -> List[str]:
    """Short sentences an admin can read before approving."""
    out = []
    for n in summary["nodes"]:
        img = n["image"] or "no container image recorded"
        dig = n["image_digest"] or "no digest recorded"
        eg = (", ".join(n["egress"]) if n["egress"]
              else "no outbound network access")
        out.append("Node %s runs image %s (digest %s) and asks for: %s."
                   % (n["kind"], img, dig, eg))
    caps = summary["capabilities"]
    out.append("This app holds these extra capabilities: %s."
               % (", ".join(caps) if caps else "none"))
    out.append("It installs or updates %d workflow(s): %s."
               % (len(summary["bundle_flows"]),
                  ", ".join(w["slug"] for w in summary["bundle_flows"]) or "none"))
    out.append("Folders it can touch: %s."
               % (", ".join(summary["folders"]) or "none"))
    out.append("Webhook targets it calls: %s."
               % (", ".join(summary["webhooks"]) or "none"))
    return out


def build(db: Session, *, tenant_id: int, app, req) -> Dict[str, Any]:
    s = build_summary(db, tenant_id=tenant_id, app=app, req=req)
    return {"summary": s, "plain_language": plain_language(s),
            "consent_hash": consent_hash(s)}


def check(supplied: Optional[str], expected: str) -> Optional[str]:
    """None when approved; else the 409 error code."""
    if not supplied:
        return CONSENT_REQUIRED_CODE
    import hmac
    if not hmac.compare_digest(str(supplied).strip().lower(), expected):
        return CONSENT_STALE_CODE
    return None
