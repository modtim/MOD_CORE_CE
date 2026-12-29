"""
Worker release manifest helpers.

The API used to consult a `WORKER_AGENT_VERSION` env var to decide whether
an update was available for a worker. That was fragile — operators had
to remember to bump the env after every build, and the version string
flowing out to the Dashboard was a raw git-describe (e.g.
`fivekproject-733-ge109fd2e`) rather than a human-readable semver.

Now the source of truth is a JSON manifest at
    worker-releases/latest.json

uploaded alongside the platform binaries by `CORE/Worker/scripts/release.sh`.
The manifest shape:

    {
      "version":       "v1.0.1",
      "released_at":   "2026-04-15T16:30:00Z",
      "changelog_url": "https://...",                (optional)
      "amd64_sha256":  "hex digest of linux-amd64 binary",
      "arm64_sha256":  "hex digest of linux-arm64 binary",
      "notes":         "free-form operator notes"     (optional)
    }

All fields are optional except `version`. Missing manifests fall back to
the legacy env-var behaviour so existing deployments keep working during
the migration window. Cached for 60 seconds — operators shouldn't need
to wait more than a minute after uploading a new manifest for the
Dashboard to reflect it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

MANIFEST_OBJECT_NAME = "latest.json"
WORKER_RELEASES_BUCKET = "worker-releases"

_CACHE: Dict[str, Any] = {"manifest": None, "fetched_at": 0.0, "error": None}
_CACHE_TTL_SECONDS = 60.0
# A missing / unreachable manifest is cached too (shorter), so the heartbeat
# path does not re-hit a dead object store on every worker beat.
_NEGATIVE_CACHE_TTL_SECONDS = 30.0
# Reachability probe budget: the S3 client's own retry/backoff on a DNS or
# connect failure can take far longer than a worker's 10 s heartbeat timeout.
_PROBE_TIMEOUT_SECONDS = 1.5


def _store_reachable() -> bool:
    """Fast TCP probe of the internal object-store endpoint (VERSITYGW_INTERNAL_URL,
    default http://versitygw:7070). Deliberately independent of get_storage_config(), which
    raises when no presigned endpoint is configured (that made the probe a no-op)."""
    from urllib.parse import urlparse
    endpoint = os.environ.get("VERSITYGW_INTERNAL_URL") or "http://versitygw:7070"
    u = urlparse(endpoint if "://" in endpoint else "http://" + endpoint)
    host = u.hostname or "versitygw"
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        socket.create_connection((host, int(port)), timeout=_PROBE_TIMEOUT_SECONDS).close()
        return True
    except OSError as e:
        logger.debug("worker-releases: object store %s unreachable (%s); skipping lookup", endpoint, e)
        return False


def _fetch_manifest_from_minio() -> Optional[Dict[str, Any]]:
    """Read and parse worker-releases/latest.json from MinIO. None on any error."""
    if not _store_reachable():
        return None
    try:
        from utils.storage import get_service_client
        client = get_service_client()
        response = client.get_object(WORKER_RELEASES_BUCKET, MANIFEST_OBJECT_NAME)
        try:
            data = json.loads(response.read().decode("utf-8"))
        finally:
            response.close()
            response.release_conn()
        if not isinstance(data, dict) or not data.get("version"):
            logger.warning("worker-releases manifest missing 'version' field: %r", data)
            return None
        return data
    except Exception as e:
        # "Object not found" is the common case when no manifest has been
        # uploaded yet — we log at debug so it's not noisy.
        msg = str(e)
        if "NoSuchKey" in msg or "does not exist" in msg.lower():
            logger.debug("No worker-releases manifest present yet: %s", msg)
        else:
            logger.warning("Failed to fetch worker-releases manifest: %s", e)
        return None


def get_manifest(force_refresh: bool = False) -> Optional[Dict[str, Any]]:
    """
    Return the cached manifest dict, refreshing from MinIO if the cache has
    expired. Returns None if no manifest exists or MinIO is unreachable.
    """
    now = time.time()
    if not force_refresh:
        ttl = _CACHE_TTL_SECONDS if _CACHE["manifest"] is not None else _NEGATIVE_CACHE_TTL_SECONDS
        if _CACHE["fetched_at"] and (now - _CACHE["fetched_at"]) < ttl:
            return _CACHE["manifest"]
    manifest = _fetch_manifest_from_minio()
    _CACHE["manifest"] = manifest
    _CACHE["fetched_at"] = now
    return manifest


# vX.Y.Z[-pre][+build] with an optional leading v. Anything else ("ce",
# "dev", "docker", a raw git-describe) is NOT an authoritative release version.
_SEMVER_RE = re.compile(r"^v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.\-]+)?(?:\+[0-9A-Za-z.\-]+)?$")


def is_valid_version(value: Any) -> bool:
    """True when value looks like a real release version (vX.Y.Z[-pre])."""
    return isinstance(value, str) and bool(_SEMVER_RE.match(value.strip()))


def get_latest_version() -> Optional[str]:
    """
    Return the latest worker version string, or None if there is no
    authoritative source.

    Priority:
      1. manifest.version (uploaded by release.sh)
      2. WORKER_AGENT_VERSION env var (legacy fallback)
      3. None — do NOT invent a placeholder like "1.0.0". Returning None
         means `update_available` stays False everywhere; operators must
         cut a real release before Update becomes actionable. This avoids
         the infinite self-update loop where the worker downloads a
         binary whose baked-in version matches its current version, so
         the heartbeat never clears update_requested.
    """
    m = get_manifest()
    if m and is_valid_version(m.get("version")):
        return str(m["version"]).strip()
    if m and m.get("version"):
        logger.warning(
            "worker-releases manifest version %r is not semver; ignoring it "
            "(no update will be offered until a real release is published)",
            m.get("version"))
    env = os.getenv("WORKER_AGENT_VERSION", "").strip()
    return env if is_valid_version(env) else None


_SEMVER_PARTS_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.\-]+))?(?:\+[0-9A-Za-z.\-]+)?$")


def _semver_key(value: Optional[str]):
    """Sortable key for a vX.Y.Z[-pre][+build] string, or None when it is not semver.

    A release sorts AFTER its own prerelease (v1.1.2 > v1.1.2-rc1); prerelease
    identifiers compare numerically when both are numbers, else as text.
    """
    if not isinstance(value, str):
        return None
    m = _SEMVER_PARTS_RE.match(value.strip())
    if not m:
        return None
    major, minor, patch = (int(m.group(i)) for i in (1, 2, 3))
    pre = m.group(4)
    if pre is None:
        return (major, minor, patch, 1, ())
    ids = tuple((0, int(x), "") if x.isdigit() else (1, 0, x) for x in pre.split("."))
    return (major, minor, patch, 0, ids)


def version_is_newer(latest: Optional[str], current: Optional[str]) -> bool:
    """True only when ``latest`` is strictly NEWER than ``current``.

    A worker AHEAD of the published manifest (a freshly installed v1.1.4 while the
    manifest still says v1.1.1) must never be offered the older release: that was a
    downgrade through the Update button and the heartbeat's drain-then-self-update
    flow. Versions that are not semver (a git-describe string) cannot be ordered,
    so they keep the legacy "differs" behaviour.
    """
    lk, ck = _semver_key(latest), _semver_key(current)
    if lk is None or ck is None:
        return bool(latest) and bool(current) and str(latest).strip() != str(current).strip()
    return lk > ck


def is_update_available(worker_version: Optional[str]) -> bool:
    """
    True only when we have an authoritative latest version AND it differs
    from what the worker is running. Unset / unknown latest => False.
    """
    latest = get_latest_version()
    if not latest or not worker_version:
        return False
    return version_is_newer(latest, worker_version)


def get_latest_release_info() -> Dict[str, Any]:
    """Full release metadata for the Dashboard — always returns a dict."""
    m = get_manifest() or {}
    return {
        "version": get_latest_version(),
        "released_at": m.get("released_at"),
        "changelog_url": m.get("changelog_url"),
        "amd64_sha256": m.get("amd64_sha256"),
        "arm64_sha256": m.get("arm64_sha256"),
        "notes": m.get("notes"),
        "source": "manifest" if m else "env",
    }
