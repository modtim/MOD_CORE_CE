"""KEEP-WARM-1.1.3 (c): the heartbeat -> placement wire for warm slots.

The worker reports ``warm_slots`` on every heartbeat: the keys of its IDLE
keep-warm containers, ``"<tenant>|<image digest>|<node>"`` (never container or
volume ids). The heartbeat ingest stores the sanitised list on
``WorkerLicense.hardware_specs`` (JSON, no migration) together with
``warm_slots_at``. ``worker_warm_metadata`` is the read side: it turns a stored
hardware_specs into the ``{"warm_slots": [...]}`` entry that
``scheduler.queue_packer.QueuePacker`` takes in its ``worker_metadata``.

Pure module (stdlib only) so both the router and the scheduler can import it
without a cycle. A stale reading is ignored: a slot hint that has outlived its
container is worse than none, and the worker re-checks the full pool key at
acquire time anyway, so a hint can never cause a reuse the pool would refuse.
"""
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

WARM_SLOTS_CAP = 256          # sanity bound on untrusted worker input
WARM_SLOT_KEY_MAX_LEN = 300
WARM_SLOTS_MAX_AGE_S = 120    # ~4 missed beats -> hint ignored


def sanitize_warm_slots(raw: Any) -> List[str]:
    """Untrusted worker input -> list of well-formed unique slot keys.

    A key must be a string of exactly three non-empty '|'-separated parts whose
    first part is an integer tenant id (0 = platform)."""
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    seen = set()
    for v in raw:
        if not isinstance(v, str) or len(v) > WARM_SLOT_KEY_MAX_LEN or v in seen:
            continue
        parts = v.split("|")
        if len(parts) != 3 or not all(parts):
            continue
        try:
            int(parts[0])
        except ValueError:
            continue
        seen.add(v)
        out.append(v)
        if len(out) >= WARM_SLOTS_CAP:
            break
    return out


def worker_warm_metadata(hardware_specs: Optional[Dict[str, Any]],
                         now: Optional[datetime] = None,
                         max_age_s: int = WARM_SLOTS_MAX_AGE_S) -> Dict[str, Any]:
    """{"warm_slots": [...]} for QueuePacker.worker_metadata, or {} when the
    worker reports none / the reading is stale / the stamp is unreadable."""
    hw = hardware_specs if isinstance(hardware_specs, dict) else {}
    slots = sanitize_warm_slots(hw.get("warm_slots"))
    if not slots:
        return {}
    at = hw.get("warm_slots_at")
    try:
        stamp = datetime.fromisoformat(at) if isinstance(at, str) else None
    except ValueError:
        stamp = None
    if stamp is None:
        return {}
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    cur = now or datetime.now(timezone.utc)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    if (cur - stamp).total_seconds() > max_age_s:
        return {}
    return {"warm_slots": slots}


def build_worker_metadata(workers: Dict[str, Optional[Dict[str, Any]]],
                          now: Optional[datetime] = None) -> Dict[str, Dict[str, Any]]:
    """{worker_name: hardware_specs} -> QueuePacker worker_metadata (only the
    workers that currently hold warm slots get an entry)."""
    out: Dict[str, Dict[str, Any]] = {}
    for name, hw in (workers or {}).items():
        meta = worker_warm_metadata(hw, now=now)
        if meta:
            out[name] = meta
    return out


def normalize_digest(d: Any) -> str:
    """Canonical "sha256:<lowercase hex>" (the worker's normalizeDigest), or ""."""
    if not isinstance(d, str) or not d.strip():
        return ""
    d = d.strip().lower()
    return d if d.startswith("sha256:") else "sha256:" + d


def resolve_task_warm_fields(db: Any, task: Any, node_kind: Optional[str],
                             cache: Optional[Dict[Any, str]] = None) -> Dict[str, Any]:
    """The task half of the warm-slot key: {"warm_tenant_id", "warm_image_digest"}
    or {} when the digest cannot be resolved (no bonus, cold placement).

    The tenant is ALWAYS the task's own tenant (never a wildcard, never a
    default). The digest is the one the worker will execute, in the same order
    dispatch uses: the run's pinned NodeVersion, else a digest already on the
    payload, else the current tenant-scoped NodeDefinition build. Any lookup
    failure -> {} (placement unchanged). ``cache`` memoises the node-definition
    lookup per (tenant, node_kind) across one scheduling pass."""
    tenant = getattr(task, "tenant_id", None)
    if tenant is None or not node_kind:
        return {}
    try:
        tenant = int(tenant)
    except (TypeError, ValueError):
        return {}
    digest = ""
    try:
        run_id = getattr(task, "node_run_id", None)
        if run_id:
            import crud
            pin = crud.resolve_node_run_pin(db, run_id)
            if pin is not None:
                digest = normalize_digest(getattr(pin, "image_digest", None))
        if not digest:
            payload = getattr(task, "task_payload", None) or {}
            digest = normalize_digest(payload.get("image_digest"))
        if not digest:
            key = (tenant, node_kind)
            if cache is not None and key in cache:
                digest = cache[key]
            else:
                from crud.worker_tasks_status import get_node_definition_for_tenant
                nd = get_node_definition_for_tenant(db, node_kind, tenant)
                digest = normalize_digest(getattr(nd, "image_digest", None))
                if cache is not None:
                    cache[key] = digest
    except Exception:
        return {}
    if not digest:
        return {}
    return {"warm_tenant_id": tenant, "warm_image_digest": digest}
