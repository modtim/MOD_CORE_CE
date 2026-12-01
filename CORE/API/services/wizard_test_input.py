"""workflow-agentic-execution-loop §wizard-agentic-loop — test-input
selection for the agentic loop.

Three-tier fallback chain. The wizard agent calls `select_test_input`
once per iteration; the returned descriptor tells the dispatcher
which content_hash to use as the workflow's input.

  Tier 1 — TENANT_RECENT
      A recent Cog uploaded by the tenant whose latest_version
      content_blob.file_extension matches the candidate graph's
      input-node expected type. Why first: tenants get the most
      realistic + cheapest test (no MinIO upload, content already
      in their bucket).

  Tier 2 — CROSS_TENANT_SAMPLE
      A curated, opt-in sample registered in the platform-shared
      `wizard_test_corpus` (the seed pool registered in Section 0's
      Phase 1 work). Why second: when a tenant has no matching
      uploads, fall back to a vetted public sample for the same type.

  Tier 3 — GENERATED_STANDIN
      A synthetic stand-in produced on-the-fly. For images: a 64x64
      single-color PNG. For text: a one-sentence Lorem-Ipsum blob.
      For JSON: a minimal schema-shaped stub. Written to MinIO under
      `_wizard_test_runs/<wizard_session_id>/standin_<i>/` so it
      participates in the existing sandbox cleanup sweep.

The descriptor schema (persisted to wizard_test_runs.test_input_descriptor):

  {
    "tier": "tenant_recent" | "cross_tenant_sample" | "generated_standin",
    "content_hash": "<sha256>",          # populated for tier 1/2 only
    "minio_pointer": "tenant-<id>-files/<...>",
    "file_extension": "png",
    "mime_type": "image/png",
    "input_type": "image",
    "source_cog_id": <int|null>,         # tier 1 only
    "sample_id": <int|null>,             # tier 2 only
    "generated_size_bytes": <int|null>,  # tier 3 only
    "selected_at": "<iso8601>",
  }

The selector returns None when ALL three tiers fail (e.g. unknown
input type AND no MinIO credentials). The caller must surface this
as a NEEDS_USER_CLARIFICATION verdict — the agent can't iterate
without an input.
"""
from __future__ import annotations

import hashlib
import io
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------
# Descriptor + tier
# ---------------------------------------------------------------------

@dataclass
class TestInputDescriptor:
    tier: str  # one of {tenant_recent, cross_tenant_sample, generated_standin}
    minio_pointer: str
    file_extension: str
    input_type: str
    content_hash: Optional[str] = None
    mime_type: Optional[str] = None
    source_cog_id: Optional[int] = None
    sample_id: Optional[int] = None
    generated_size_bytes: Optional[int] = None
    selected_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(),
    )

    def as_dict(self) -> Dict[str, Any]:
        return {
            "tier": self.tier,
            "minio_pointer": self.minio_pointer,
            "file_extension": self.file_extension,
            "input_type": self.input_type,
            "content_hash": self.content_hash,
            "mime_type": self.mime_type,
            "source_cog_id": self.source_cog_id,
            "sample_id": self.sample_id,
            "generated_size_bytes": self.generated_size_bytes,
            "selected_at": self.selected_at,
        }


# Input-type → list of acceptable file extensions. The wizard agent's
# Builder emits graphs whose input nodes declare `input_type`
# (image / text / json / csv / mesh / audio / video). We use this to
# pick a Cog whose ContentBlob.file_extension matches.
_INPUT_TYPE_EXTENSIONS = {
    "image":   ["png", "jpg", "jpeg", "tif", "tiff", "webp"],
    "text":    ["txt", "md"],
    "json":    ["json"],
    "csv":     ["csv"],
    "mesh":    ["obj", "fbx", "glb", "gltf"],
    "audio":   ["wav", "mp3", "flac", "m4a"],
    "video":   ["mp4", "mov", "avi", "webm"],
    "file":    [],  # wildcard — any extension acceptable
    "resource": [], # generic file container (e.g. Resource Input) — wildcard
    "binary":  [],  # wildcard
    "blob":    [],  # wildcard
    "3d_model": ["obj", "fbx", "glb", "gltf", "stl"],
    "pdf":      ["pdf"],
    "document": ["pdf", "doc", "docx", "txt", "md", "rtf", "odt"],
}

# Generic file-container input types accept ANY uploaded file as a test input.
# Kept in sync with services/port_type_enforcement._GENERIC_FILE_TYPES.
_GENERIC_FILE_INPUT_TYPES = {"file", "resource", "binary", "blob"}


def _expected_input_type(candidate_graph: Dict[str, Any]) -> Optional[str]:
    """Read the input-node type from the candidate graph. Returns None
    when no input node is present (graph likely starts from a system
    source — fan-in / scheduled trigger), in which case test input
    selection is skipped at the agent driver level."""
    nodes = (candidate_graph or {}).get("nodes") or []
    for n in nodes:
        if not isinstance(n, dict):
            continue
        ntype = n.get("type")
        data = n.get("data") or {}
        nd_name = (data.get("nodeDefinitionName") or "").lower()
        kind = (data.get("node_kind") or "").lower()
        is_input_node = (
            ntype == "input"
            or kind.endswith("_input")
            or nd_name.endswith("_input")
        )
        if is_input_node:
            schema = data.get("input_schema") or {}
            t = (schema.get("input_type") or "").strip().lower()
            if t and t not in ("", "none"):
                return t
            if kind.endswith("_input"):
                return kind[: -len("_input")]
            if nd_name.endswith("_input"):
                prefix = nd_name[: -len("_input")]
                if prefix in _INPUT_TYPE_EXTENSIONS:
                    return prefix
                return "file"
            for known_type in _INPUT_TYPE_EXTENSIONS:
                if known_type in nd_name:
                    return known_type
            return "file"

    # Loose-graph fallback. Wizard builders backed by a small model emit a
    # human-readable graph (`type: "PDF Input"`, `data.label`, `data.input_type`)
    # rather than the strict input_schema/node_kind shape above, and input
    # selection runs BEFORE the graph is enriched to real node definitions. So
    # if the strict pass found no input node, detect one loosely: a node whose
    # type/name/label reads like an input, or any node that declares an
    # `input_type`. Only the strict pass short-circuits on the first input node;
    # this fallback scans all nodes.
    for n in nodes:
        if not isinstance(n, dict):
            continue
        data = n.get("data") or {}
        text = " ".join(str(x).lower() for x in (
            n.get("type"), data.get("label"), data.get("nodeDefinitionName"),
            data.get("node_kind"), data.get("name"),
        ) if x)
        declared = str(data.get("input_type") or "").strip().lower()
        looks_like_input = "input" in text or "upload" in text
        if not (looks_like_input or (declared and declared not in ("", "none"))):
            continue
        # Prefer an explicit declared type, then a type keyword in the text,
        # then the generic wildcard 'file' so any uploaded file matches.
        if declared and declared not in ("", "none"):
            return declared
        for known_type in _INPUT_TYPE_EXTENSIONS:
            if known_type in text:
                return known_type
        return "file"
    return None


# ---------------------------------------------------------------------
# Tier 1 — tenant uploads
# ---------------------------------------------------------------------

def _pick_tenant_cog(
    db: Session, tenant_id: int, input_type: str, *, look_back_limit: int = 100,
) -> Optional[TestInputDescriptor]:
    """Find a recent Cog the tenant has uploaded whose latest blob's
    extension matches `input_type`. Returns None on no match.

    Excludes:
      - system-generated cogs (workflow outputs aren't a test input)
      - hidden cogs (UI-hidden = not a test candidate the tenant
        thinks about)
      - soft-deleted cogs (covered by SoftDeleteMixin's listener)

    Limited to `look_back_limit` most recent rows so the scan is O(1)
    per tenant regardless of corpus size.
    """
    import models
    accept_exts = set(_INPUT_TYPE_EXTENSIONS.get(input_type, []))
    # Wildcard when the type is an explicit generic container OR when it's an
    # input type we don't have an extension mapping for. An unmapped type
    # (e.g. a novel node's declared type) should still accept whatever the
    # tenant just uploaded rather than dead-end at "no matching file".
    is_wildcard = (
        input_type in _GENERIC_FILE_INPUT_TYPES
        or input_type not in _INPUT_TYPE_EXTENSIONS
    )

    q = (
        db.query(models.Cog)
        .filter(
            models.Cog.tenant_id == tenant_id,
            models.Cog.is_system_generated == False,  # noqa: E712
            models.Cog.is_hidden == False,            # noqa: E712
            models.Cog.cog_type == models.CogType.FILE,
        )
        .order_by(models.Cog.created_at.desc())
        .limit(look_back_limit)
    )
    for cog in q.all():
        # Resolve the cog's content. Uploaded files (POST /files/upload) are
        # keyed by ContentBlob.cog_id and have NO Version row, so the
        # version→content_id path finds nothing for them. Prefer the version
        # path when present (versioned cogs), else fall back to the blob that
        # points directly at this cog — that's the real linkage for uploads.
        blob = None
        if cog.latest_version_id:
            version = db.query(models.Version).filter(
                models.Version.id == cog.latest_version_id,
            ).first()
            if version is not None and version.content_id:
                blob = db.query(models.ContentBlob).filter(
                    models.ContentBlob.id == version.content_id,
                    models.ContentBlob.tenant_id == tenant_id,
                ).first()
        if blob is None:
            blob = (
                db.query(models.ContentBlob)
                .filter(
                    models.ContentBlob.cog_id == cog.id,
                    models.ContentBlob.tenant_id == tenant_id,
                )
                .first()
            )
        if blob is None:
            continue
        ext = (blob.file_extension or "").lower().lstrip(".")
        # Derive extension from the cog/file name when the blob didn't record
        # one, so matching still works for older/edge uploads.
        if not ext and cog.name and "." in cog.name:
            ext = cog.name.rsplit(".", 1)[-1].lower()
        if is_wildcard or ext in accept_exts:
            return TestInputDescriptor(
                tier="tenant_recent",
                minio_pointer=f"tenant-{tenant_id}-files/{blob.id}",
                file_extension=ext,
                mime_type=blob.mime_type,
                input_type=input_type,
                content_hash=blob.id,
                source_cog_id=cog.id,
            )
    return None


# ---------------------------------------------------------------------
# Tier 2 — cross-tenant samples
# ---------------------------------------------------------------------

def _pick_cross_tenant_sample(
    db: Session, input_type: str,
) -> Optional[TestInputDescriptor]:
    """Pick a sample from the platform-shared corpus. The corpus is a
    minimal in-process registry (extends later to a DB table). Each
    entry is keyed by input_type and points at a stable content_hash
    that exists in the platform tenant's bucket.

    Pre-launch: the registry is intentionally empty. The seeded-corpus
    work lands as a follow-up (see tasks.md §1.6 — wizard_test_corpus_-
    provenance table is the persistence target). Returns None until
    samples are populated.
    """
    samples = _PLATFORM_SAMPLE_REGISTRY.get(input_type)
    if not samples:
        return None
    s = samples[0]  # deterministic for now; later: cycle / weighted
    return TestInputDescriptor(
        tier="cross_tenant_sample",
        minio_pointer=s["minio_pointer"],
        file_extension=s["file_extension"],
        mime_type=s.get("mime_type"),
        input_type=input_type,
        content_hash=s.get("content_hash"),
        sample_id=s.get("sample_id"),
    )


# Pre-launch: empty. The Section 0 wizard_test_corpus_provenance table
# was removed during cleanup; the seeded-corpus follow-up will reuse
# this dict as the in-memory cache, hydrated from a future table.
_PLATFORM_SAMPLE_REGISTRY: Dict[str, List[Dict[str, Any]]] = {}


def register_platform_sample(input_type: str, sample: Dict[str, Any]) -> None:
    """Test hook + future seeded-corpus entry point. Registers a sample
    in the platform registry. Validates the shape so tests catch typos
    early."""
    required = {"minio_pointer", "file_extension"}
    if not required.issubset(sample.keys()):
        raise ValueError(
            f"platform sample requires keys {required}, got {set(sample.keys())}"
        )
    _PLATFORM_SAMPLE_REGISTRY.setdefault(input_type, []).append(sample)


def clear_platform_samples() -> None:
    """Test-helper — reset the registry between cases."""
    _PLATFORM_SAMPLE_REGISTRY.clear()


# ---------------------------------------------------------------------
# Tier 3 — generated stand-in
# ---------------------------------------------------------------------

def _generate_standin(
    wizard_session_id: str, iteration_n: int, input_type: str, tenant_id: int,
    *,
    minio_writer=None,
) -> Optional[TestInputDescriptor]:
    """Produce a tiny synthetic input for `input_type` and write it
    to MinIO under the sandbox prefix.

    For test isolation, `minio_writer` is dependency-injected: in
    production it's `services.minio_writer.put_bytes`; tests pass a
    fake that just returns the would-be pointer without I/O.

    Returns None when the input_type isn't synthesizable
    (e.g., 3d_model, mesh, video — too large to fake cheaply). The
    caller surfaces this to the user as a clarification request.
    """
    if input_type == "image":
        import struct, zlib as _zlib
        w, h = 100, 100
        raw_rows = b""
        for y in range(h):
            raw_rows += b"\x00"
            for x in range(w):
                r = int(255 * x / w)
                g = int(255 * y / h)
                b_val = 128
                raw_rows += struct.pack("BBBB", r, g, b_val, 255)
        def _png_chunk(ctype, data):
            c = ctype + data
            return struct.pack(">I", len(data)) + c + struct.pack(">I", _zlib.crc32(c) & 0xFFFFFFFF)
        ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
        idat = _zlib.compress(raw_rows)
        payload = (
            b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", idat)
            + _png_chunk(b"IEND", b"")
        )
        ext = "png"
        mime = "image/png"
    elif input_type == "text":
        payload = b"The quick brown fox jumps over the lazy dog.\n"
        ext = "txt"
        mime = "text/plain"
    elif input_type == "json":
        payload = b'{"sample": true, "value": 42}\n'
        ext = "json"
        mime = "application/json"
    elif input_type == "csv":
        payload = b"id,name,value\n1,sample,42\n"
        ext = "csv"
        mime = "text/csv"
    else:
        return None  # unsupported type for stand-in generation

    content_hash = hashlib.sha256(payload).hexdigest()
    pointer = content_hash
    bucket_pointer = f"tenant-{tenant_id}-files/{content_hash}"
    if minio_writer is not None:
        try:
            minio_writer(pointer, payload, mime)
        except Exception as e:
            logger.warning(
                "wizard_test_input: standin upload failed (%s) — proceeding "
                "with descriptor only", e,
            )
    return TestInputDescriptor(
        tier="generated_standin",
        minio_pointer=pointer,
        file_extension=ext,
        mime_type=mime,
        input_type=input_type,
        content_hash=content_hash,
        generated_size_bytes=len(payload),
    )


# ---------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------

def select_test_input(
    db: Session,
    *,
    tenant_id: int,
    candidate_graph: Dict[str, Any],
    wizard_session_id: str,
    iteration_n: int,
    minio_writer=None,
) -> Optional[TestInputDescriptor]:
    """Walk the three tiers and return the first matching descriptor,
    or None when none of them produce a viable input.

    `minio_writer` is injected so unit tests can verify tier-3
    generation without an actual MinIO put. Pass None in tests to
    skip the upload (descriptor still returned).
    """
    if not tenant_id:
        return None
    input_type = _expected_input_type(candidate_graph)
    if not input_type:
        # No input node in the graph — agent loop signals this case
        # explicitly. Returning None here is a hard fail.
        return None

    # Tier 1 — tenant uploads
    desc = _pick_tenant_cog(db, tenant_id, input_type)
    if desc is not None:
        return desc

    # Tier 2 — cross-tenant samples
    desc = _pick_cross_tenant_sample(db, input_type)
    if desc is not None:
        return desc

    # Tier 3 — generated stand-in
    return _generate_standin(
        wizard_session_id, iteration_n, input_type, tenant_id,
        minio_writer=minio_writer,
    )
