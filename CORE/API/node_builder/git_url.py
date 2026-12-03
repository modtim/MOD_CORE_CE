"""Normalise GitHub/GitLab web URLs into proper git clone / pip git URLs.

README-driven extraction (Git mode) regularly lifts browser URLs such as
``https://github.com/qubvel/efficientnet/tree/v0.0.4`` into install steps
(``pip install -U git+https://github.com/qubvel/efficientnet/tree/v0.0.4``).
Neither ``git clone`` nor pip understands a ``/tree/<ref>`` path, so the build
fails deterministically (v1.1.2 git-mode proof, repo efficientnet).

Pure functions, no network. Used by:
  * node_builder.build_plan.dispatcher / extractors.git (clone URL + ref)
  * node_builder.build_plan.extractors.git (install_steps)
  * node_builder.build_plan.renderer (defence in depth for repaired steps)

Known limit: a web URL ``/tree/<ref>/<subpath>`` takes the FIRST path segment
after ``tree`` as the ref (a branch name that itself contains ``/`` is
indistinguishable from ``<ref>/<subpath>`` without asking the host).
"""
from __future__ import annotations

import re
from typing import Optional, Tuple
from urllib.parse import urlsplit

# Path markers that mean "this is a browser page, not a repo root".
# `-/tree` is GitLab's form (group/sub/repo/-/tree/<ref>).
_GITLAB_DASH = "/-/"
_WEB_MARKERS = ("/tree/", "/blob/", "/commit/", "/releases/tag/", "/raw/")
_WEB_END_MARKERS = ("/tree", "/blob")  # "<repo>/tree" with nothing after

# Fragments pip understands on a VCS URL; anything else (#readme, #L10) is a
# browser anchor and is dropped.
_PIP_FRAGMENT_KEEP = re.compile(r"^(?:egg|subdirectory|sha1|sha256)=", re.I)

_PIP_GIT_RE = re.compile(r"git\+(?:https?|ssh|git)://[^\s'\"`;|&)]+")


def _split_web_path(path: str) -> Tuple[str, Optional[str], bool]:
    """Return (repo_path, ref, was_web). ``path`` has a leading slash."""
    for marker in (_GITLAB_DASH,):
        idx = path.find(marker)
        if idx > 0:
            rest = path[idx + len(marker):]
            parts = rest.split("/")
            ref = parts[1] if len(parts) > 1 and parts[0] in (
                "tree", "blob", "raw", "commits", "tags") else None
            return path[:idx], ref or None, True
    best = None
    for marker in _WEB_MARKERS:
        idx = path.find(marker)
        if idx > 0 and (best is None or idx < best[0]):
            best = (idx, marker)
    if best:
        idx, marker = best
        ref = path[idx + len(marker):].split("/")[0] or None
        return path[:idx], ref, True
    for marker in _WEB_END_MARKERS:
        if path.endswith(marker) and path[: -len(marker)].count("/") >= 2:
            return path[: -len(marker)], None, True
    return path, None, False


def _strip_repo_path(path: str) -> str:
    path = path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return path


def split_repo_url(url: str) -> Tuple[str, Optional[str]]:
    """``https://host/org/repo/tree/v1#x`` -> (``https://host/org/repo``, ``v1``).

    Strips query, fragment, trailing slash and ``.git``. A plain clone URL
    comes back unchanged (minus those suffixes) with ref ``None``. Non-http(s)
    inputs (ssh/scp style) are returned stripped of whitespace only.
    """
    url = (url or "").strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return url, None
    repo_path, ref, _ = _split_web_path(parts.path)
    repo_path = _strip_repo_path(repo_path)
    return f"{parts.scheme}://{parts.netloc}{repo_path}", ref


def pip_git_spec(url: str, ref: Optional[str] = None) -> str:
    """Proper ``git+https://host/org/repo.git[@ref]`` for a repo URL."""
    base, url_ref = split_repo_url(url)
    ref = (ref or url_ref or "").strip()
    spec = f"git+{base}.git"
    return f"{spec}@{ref}" if ref else spec


def _fix_one_pip_url(match: "re.Match[str]") -> str:
    raw = match.group(0)
    body = raw[len("git+"):]
    base, _, frag = body.partition("#")
    parts = urlsplit(base)
    if not parts.netloc:
        return raw
    repo_path, ref, was_web = _split_web_path(parts.path)
    if not was_web:
        return raw  # already a pip-style URL; leave byte-for-byte
    repo_path = _strip_repo_path(repo_path)
    out = f"git+{parts.scheme}://{parts.netloc}{repo_path}.git"
    if ref:
        out += f"@{ref}"
    if frag and _PIP_FRAGMENT_KEEP.match(frag):
        out += f"#{frag}"
    return out


def normalise_pip_git_urls(text: str) -> str:
    """Rewrite every ``git+<web url>`` inside ``text`` (a pip command, a
    requirements line, a Dockerfile RUN body) to a real pip git URL. Text
    with no browser-style git URL is returned unchanged."""
    if not text or "git+" not in text:
        return text
    return _PIP_GIT_RE.sub(_fix_one_pip_url, text)
