"""GIT-BROKER-QUARANTINE-1128 — the API-side quarantine engine (C12/C11).

The git-gate sidecar (CORE/DockerContainers/git-gate/gate.py, C12) is the ONLY
place MOD runs git; the API never starts git and never parses a pack. What the
API does is (1) FRAME the pack bytes and ship them to the gate over the
internal network, and (2) JUDGE the small JSON facts that come back. The
judgement here is PURE python (no network, no DB, no git, no shell-outs,
no env reads) so the policy logic is testable without docker:

  GateClient(base_url, timeout, transport)  -> health/tips/prime/check
  encode_frame(meta, pack)                  -> the 4-byte BE JSON + pack wire
  gate_key(stack_id, alias)                 -> "<stack_id>-<alias>" (C12 key)
  evaluate_verdict(facts, policy_repo, ...) -> QuarantineVerdict (pure)
  check_push(...)                           -> client.check + evaluate_verdict

Fail-closed contract (C11/C12): a gate that is unreachable, times out, answers
5xx or 507, or answers with JSON missing the documented keys raises
QuarantineError — the WIRE brief maps that to 503 quarantine_unavailable and
forwards NOTHING. A gate that REFUSES the pack (422 pack_rejected) or says the
body was too large for it (413) returns a verdict-shaped dict, not an error:
evaluate_verdict turns those into 400 malformed_push reason pack_rejected.
429 repo_busy raises QuarantineError("repo_busy") (WIRE maps it to 429
git_concurrency_limited); an oversized pack is refused LOCALLY
(QuarantineError("pack_too_large")) before any gate call.

No policy lives in the gate: patterns, merge rules and caps are decided here.
"""
from __future__ import annotations

import fnmatch
import json
import re
import struct
from dataclasses import dataclass, field

import httpx

GATE_FRAME_CONTENT_TYPE = "application/x-mod-gate-frame"
GATE_MAX_RESPONSE_BYTES = 1024 * 1024  # response bodies are capped before parse
GATE_KEY_RE = re.compile(r"^[0-9]{1,12}-[a-z][a-z0-9_]{0,31}$")
_ZERO_SHA = "0" * 40

# C12 documented response keys per endpoint: a response missing one of them is
# a gate we do not understand -> fail closed. Extra keys are ignored.
_EXPECTED_KEYS = {
    "health": ("ok", "git", "scratch_free_bytes"),
    "tips": ("refs", "primed_at"),
    "prime": ("ok", "objects", "refs"),
    "check": ("ok", "object_count", "pack_bytes", "commit_count",
              "truncated", "commits", "tips"),
}


class QuarantineError(Exception):
    """Fail-closed transport failure. The message is ALWAYS one fixed code
    string (gate_unavailable / repo_busy / gate_timeout / gate_bad_response /
    pack_too_large / bad_gate_key) — never upstream text, never a path, never
    pack bytes, never a credential."""
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class QuarantineVerdict:
    """The policy answer about one push. `code`/`reason` are the C11/C7 code
    set (ref_denied | malformed_push); the verdict NEVER carries an email, a
    name, a sha list or pack content — only counts and the (ref, new) tips of
    the non-delete commands."""
    ok: bool
    code: str | None = None
    reason: str | None = None
    commits_checked: int = 0
    tips: list[tuple[str, str]] = field(default_factory=list)


def _cmd_field(cmd, name: str):
    """One command field from EITHER shape: a dict (gate JSON / tests) or a
    services.stack_git_pktline.Cmd dataclass (the router's parsed push)."""
    if isinstance(cmd, dict):
        return cmd.get(name)
    return getattr(cmd, name, None)


def _delete(cmd) -> bool:
    """A receive-pack command is a delete when its `new` field is all zeros."""
    new = _cmd_field(cmd, "new")
    return isinstance(new, str) and set(new) == {"0"}


def needs_check(commands) -> bool:
    """True when the push carries at least one non-delete command: a delete-
    only push carries no new commits, so it never needs the gate at all."""
    return any(not _delete(c) for c in commands)


def gate_key(stack_id: int, alias: str) -> str:
    """C12 repo key "<stack_id>-<alias>", validated against the key regex
    (alias = the C3 alias regex). ValueError otherwise — the key becomes a
    path component in the gate URL, so it is validated BEFORE use."""
    key = f"{int(stack_id)}-{alias}"
    if not GATE_KEY_RE.match(key):
        raise ValueError("bad_gate_key")
    return key


def encode_frame(meta: dict, pack: bytes) -> bytes:
    """The C12 wire: 4-byte big-endian N, N bytes of compact UTF-8 JSON, then
    the pack bytes (may be empty)."""
    blob = json.dumps(meta, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return struct.pack(">I", len(blob)) + blob + pack


_GATE_KEY_HEADER = "X-Gate-Key"
_GATE_KEY_FILE_DEFAULT = "/run/secrets/git_gate_key"
# L-1: the gate lives on an internal compose network. Only a single-label
# compose service name or loopback may receive the shared key header.
_ALLOWED_GATE_HOST_RE = re.compile(r"^[a-z0-9-]+$")
_ALLOWED_GATE_LOOPBACK = frozenset({"127.0.0.1", "localhost"})


def _gate_key_allowed_host(url: str) -> bool:
    parsed = httpx.URL(url)
    host = parsed.host or ""
    return bool(_ALLOWED_GATE_HOST_RE.fullmatch(host)
                or host in _ALLOWED_GATE_LOOPBACK)


def _read_gate_key(path: str) -> str:
    """The shared secret. The file is NEVER logged and NEVER included in an
    exception message or audit row: only the fixed code `gate_key_missing`
    leaves this function."""
    if not path or not isinstance(path, str):
        raise QuarantineError("gate_key_missing")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            key = fh.read().strip()
    except (OSError, UnicodeError):
        raise QuarantineError("gate_key_missing") from None
    if not key:
        raise QuarantineError("gate_key_missing")
    return key


class GateClient:
    """Sync httpx client for the git-gate sidecar. The shared key is read from
    the platform settings file at construction, cached in memory, and sent as
    `X-Gate-Key` on EVERY request except /healthz. On a 401 it re-reads the
    file ONCE (rotated key) and retries. A missing/empty file fails CLOSED with
    `gate_key_missing`; the key is never logged or put in an error string.
    Frame POSTs carry content-type application/x-mod-gate-frame. `transport`
    is the test seam (httpx.MockTransport); production passes None."""

    def __init__(self, base_url: str, *, timeout: float = 90.0,
                 transport: httpx.BaseTransport | None = None,
                 key_file: str = _GATE_KEY_FILE_DEFAULT,
                 key_value: str | None = None):
        self.base_url = _validated_base(base_url)
        self.timeout = float(timeout)
        # L-1: refuse to send the key to an arbitrary host. The settings value
        # is admin-controlled; an allowlist keeps a hostile value from
        # stealing the key on the first call.
        if not _gate_key_allowed_host(self.base_url) and key_value is None:
            raise ValueError("bad_gate_url_host")
        self.key_file = key_file
        # `key_value` is ONLY a test seam (non-secret sentinel): production
        # never passes it and always reads the mounted file.
        self._key_value = key_value  # test-only sentinel; None in production
        self._gate_key = (key_value if key_value is not None
                          else _read_gate_key(key_file))
        self._client = httpx.Client(base_url=self.base_url, timeout=self.timeout,
                                    transport=transport)

    def _request(self, method: str, path: str, *, body: bytes | None = None):
        """The ONLY network calls in this module. Fail closed on any transport
        error; map the C12 error codes per the contract. /healthz is the one
        unauthenticated endpoint and NEVER receives the key."""
        headers = {}
        if body is not None:
            headers["Content-Type"] = GATE_FRAME_CONTENT_TYPE
        if path != "/healthz":
            headers[_GATE_KEY_HEADER] = self._gate_key
        kw = {"headers": headers}
        if body is not None:
            kw["content"] = body
        try:
            resp = self._client.request(method, path, **kw)  # ssrf-ok: validated internal gate_url from platform settings, never a request value
            if resp.status_code == 401 and path != "/healthz":
                # rotate once: re-read the file, retry once, never log the key.
                rotated = (self._key_value if self._key_value is not None
                           else _read_gate_key(self.key_file))
                headers[_GATE_KEY_HEADER] = rotated
                resp = self._client.request(method, path, **kw)  # ssrf-ok: validated internal gate_url from platform settings, never a request value
                if resp.status_code == 401:
                    raise QuarantineError("gate_bad_response") from None
                self._gate_key = rotated
        except httpx.HTTPError:
            raise QuarantineError("gate_unavailable") from None
        return self._decode(resp)

    def _decode(self, resp) -> dict:
        status = resp.status_code
        if status == 429:
            raise QuarantineError("repo_busy")
        if status == 504:
            raise QuarantineError("gate_timeout")
        if status == 413:
            return {"ok": False, "error": "too_large"}
        if status == 422:
            # 12-21.REPO-ACCESS-GRANTS (§6): the 422 BODY distinguishes a
            # GRANT path refusal (path_denied) from a malformed pack. An
            # absent/unknown/unparseable body keeps the C12 default
            # (pack_rejected) — never a pass, never a stranger reason.
            err = None
            try:
                body = json.loads(
                    resp.content[:GATE_MAX_RESPONSE_BYTES].decode("utf-8"))
                if isinstance(body, dict):
                    err = body.get("error")
            except (ValueError, UnicodeError):
                err = None
            return {"ok": False,
                    "error": err if err in ("pack_rejected",
                                            "path_denied") else "pack_rejected"}
        if status >= 500:
            raise QuarantineError("gate_unavailable")
        if status != 200:
            raise QuarantineError("gate_bad_response")
        raw = resp.content[:GATE_MAX_RESPONSE_BYTES]
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            raise QuarantineError("gate_bad_response") from None
        if not isinstance(payload, dict):
            raise QuarantineError("gate_bad_response")
        return payload

    def _expect(self, op: str, payload: dict) -> dict:
        """A gate error verdict (422/413) passes through; a SUCCESS response
        missing a documented key is a gate we do not understand -> fail
        closed. Extra keys are always ignored."""
        if "error" in payload and payload.get("ok") is not True:
            return payload
        if payload.get("error") == "unauthorized":
            raise QuarantineError("gate_bad_response") from None
        for key in _EXPECTED_KEYS[op]:
            if key not in payload:
                raise QuarantineError("gate_bad_response")
        return payload

    def health(self) -> dict:
        return self._expect("health", self._request("GET", "/healthz"))

    def tips(self, key: str) -> dict[str, str]:
        payload = self._expect("tips", self._request("GET", f"/v1/repos/{key}/tips"))
        refs = payload["refs"]
        if not isinstance(refs, dict):
            raise QuarantineError("gate_bad_response")
        return refs

    def prime(self, key: str, refs: dict[str, str], pack: bytes,
              prune: bool = False) -> dict:
        meta = {"refs": refs, "prune": bool(prune)}
        return self._expect("prime", self._request(
            "POST", f"/v1/repos/{key}/prime", body=encode_frame(meta, pack)))

    def check(self, key: str, commands, pack: bytes, *,
              max_pack_bytes: int, max_commits: int,
              timeout_seconds: int, path_scope: dict | None = None) -> dict:
        """One gate /check: the frame carries the commands + caps, then the
        pushed (thin) pack bytes. -> the C12 facts dict.

        12-21.REPO-ACCESS-GRANTS (§6): ``path_scope`` (path_allow/path_deny
        lists built by stack_git_broker.path_scope_for) adds the OPTIONAL
        grant path keys to the frame — ONLY when the ladder resolved them
        (mode≠off + linked entry). An OLD gate image refuses unknown frame
        keys (400), so the keys must stay absent otherwise; the new gate
        validates them like every other frame input."""
        meta = {"commands": [{"old": str(getattr(c, "old", "")),
                              "new": str(getattr(c, "new", "")),
                              "ref": str(getattr(c, "ref", ""))}
                             if not isinstance(c, dict) else dict(c)
                             for c in commands],
                "max_pack_bytes": int(max_pack_bytes),
                "max_commits": int(max_commits),
                "timeout_seconds": int(timeout_seconds)}
        if path_scope:
            if path_scope.get("path_allow") is not None:
                meta["path_allow"] = [str(p) for p in path_scope["path_allow"]]
            if path_scope.get("path_deny"):
                meta["path_deny"] = [str(p) for p in path_scope["path_deny"]]
        return self._expect("check", self._request(
            "POST", f"/v1/repos/{key}/check", body=encode_frame(meta, pack)))


# ---------------------------------------------------------------------------
# GIT-BROKER-QUARANTINE-WIRE-1128: protocol-v2 priming helpers. The API itself
# speaks smart HTTP to the upstream with the bot credential (the gate has no
# credential and no network). Pure functions + an injectable httpx client;
# no shell-outs and no git binary in this image, and no logging of secrets.
# ---------------------------------------------------------------------------

# pkt-line helpers: reuse the command-section parser's wire encoding only
# where it fits; git protocol v2 uses the same 4-hex-digit framing.
def pkt(data: bytes) -> bytes:
    """One pkt-line: 4 hex digits = len(data) + 4, then the payload."""
    return f"{len(data) + 4:04x}".encode("ascii") + data


def parse_pkts(raw: bytes) -> list[bytes]:
    """Parse a contiguous sequence of pkt-lines.

    Captured format (tests/fixtures/git_protocol_v2_capture_1128.md): a v2
    response can hold SEVERAL sections separated by flush packets (Gitea echoes
    the request, flushes, then sends the ref lines and flushes again), and it
    can end with the END-MARKER packet `0002`. So a flush is a SECTION SEPARATOR,
    not the end of the stream, and `0002` is a zero-payload marker. A truncated
    or invalid line raises QuarantineError("upstream_fetch_failed") so the caller
    fails closed, never guessing at a partial frame.
    """
    out: list[bytes] = []
    offset = 0
    while offset + 4 <= len(raw):
        length_field = raw[offset:offset + 4]
        if length_field == b"0000":       # flush: section separator, keep going
            offset += 4
            continue
        if length_field in (b"0001", b"0002", b"0003"):
            # delim / end-marker / flush-pkt variants: zero payload, skip
            offset += 4
            continue
        try:
            length = int(length_field, 16)
        except ValueError:
            raise QuarantineError("upstream_fetch_failed") from None
        if length < 4 or offset + length > len(raw):
            raise QuarantineError("upstream_fetch_failed")
        out.append(raw[offset + 4:offset + length])
        offset += length
    if offset != len(raw):
        raise QuarantineError("upstream_fetch_failed")
    return out


_OID_RE = re.compile(rb"^[0-9a-fA-F]{40}([0-9a-fA-F]{24})?$")


def parse_ls_refs(resp_bytes: bytes) -> dict[str, str]:
    """ls-refs response -> {refname: oid}.

    REAL captured format (tests/fixtures/git_protocol_v2_capture_1128.md): the
    ref lines are `<oid> SP <refname> [SP attribute]* LF` (attributes such as
    `symref-target:refs/heads/main`); Gitea ECHOES the request (command/agent/
    capability/ref-prefix lines) before the ref lines and ends the section with
    flush + the `0002` end-marker. So every line that is not `<oid> <refname>`
    is a capability/echo line and is SKIPPED (never an error); only refs under
    refs/heads/ (the ref-prefix we asked for) are kept. An EMPTY result is
    checked by the caller (empty repo -> refs-only prime), a malformed FRAME
    still fails closed in parse_pkts.
    """
    refs: dict[str, str] = {}
    for line in parse_pkts(resp_bytes):
        body = line.rstrip(b"\n")
        parts = body.split(b" ")
        if len(parts) < 2 or not _OID_RE.match(parts[0]):
            continue   # capability / echo / ref-prefix line, not a ref
        name = parts[1].decode("ascii", "replace")
        if not name.startswith("refs/heads/"):
            continue
        refs[name] = parts[0].decode("ascii", "replace")
    return refs


def build_fetch_request(wants: list[str] | dict, haves: list[str]) -> bytes:
    """The exact protocol-v2 fetch request: no `thin-pack`, so the returned
    pack is complete and the strict gate index-pack accepts it. Haves are the
    gate tips (at most `have_cap` by the caller's truncation)."""
    if isinstance(wants, dict):
        want_names = sorted(wants.values())
    else:
        want_names = list(wants)
    # Captured client request (git sends every command/capability line with a
    # trailing LF): command, agent, object-format, delim, wants, haves,
    # request capabilities, done, flush. NO `thin-pack` capability is asked,
    # so the pack the server returns is COMPLETE.
    body = pkt(b"command=fetch\n") + pkt(b"agent=mod-git-broker\n")
    body += pkt(b"object-format=sha1\n") + b"0001"
    for sha in want_names:
        body += pkt(b"want " + sha.encode("ascii") + b"\n")
    for sha in haves:
        body += pkt(b"have " + sha.encode("ascii") + b"\n")
    body += pkt(b"ofs-delta\n") + pkt(b"no-progress\n") + pkt(b"done\n")
    return body + b"0000"


def _build_ls_refs_request() -> bytes:
    """The captured ls-refs request shape (git sends `command=ls-refs`,
    `agent=...`, `object-format=sha1`, delim, then the request capabilities
    and the ref-prefix lines, then flush)."""
    body = pkt(b"command=ls-refs\n") + pkt(b"agent=mod-git-broker\n")
    body += pkt(b"object-format=sha1\n") + b"0001"
    body += pkt(b"peel\n") + pkt(b"symrefs\n") + pkt(b"unborn\n")
    body += pkt(b"ref-prefix refs/heads/\n") + b"0000"
    return body


def _first_section(raw: bytes) -> tuple[list[bytes], bytes]:
    """The packets of the FIRST pkt-line section (up to the first flush) plus
    the remainder. Used by demux_fetch_response: the packfile section ends at
    a flush, and what follows it (`want-ref <oid>` lines, the `0002` end-marker)
    is not part of the pack."""
    out: list[bytes] = []
    offset = 0
    while offset + 4 <= len(raw):
        length_field = raw[offset:offset + 4]
        if length_field == b"0000":
            return out, raw[offset + 4:]
        if length_field in (b"0001", b"0002", b"0003"):
            offset += 4
            continue
        try:
            length = int(length_field, 16)
        except ValueError:
            raise QuarantineError("upstream_fetch_failed") from None
        if length < 4 or offset + length > len(raw):
            raise QuarantineError("upstream_fetch_failed")
        out.append(raw[offset + 4:offset + length])
        offset += length
    if offset != len(raw):
        raise QuarantineError("upstream_fetch_failed")
    return out, b""


def demux_fetch_response(resp_bytes: bytes, cap: int) -> bytes:
    """side-band-64k v2 fetch reply.

    REAL captured format: the section header packet is `packfile` + LF (NOT a
    NUL), then side-band packets with channel byte 1 = pack bytes (split at
    arbitrary points, concatenate), 2 = progress (ignore), 3 = fatal. The
    section ends at a flush; a following `want-ref` section is ignored. Channel
    3 or a malformed section -> QuarantineError("upstream_fetch_failed");
    bytes over cap -> QuarantineError("repo_too_large").
    """
    packets, _rest = _first_section(resp_bytes)
    if not packets or packets[0].rstrip(b"\n") != b"packfile":
        raise QuarantineError("upstream_fetch_failed")
    pack = bytearray()
    for line in packets[1:]:
        if not line:
            continue
        channel = line[:1]
        payload = line[1:]
        if channel == b"\x01":
            pack += payload
            if len(pack) > cap:
                raise QuarantineError("repo_too_large")
        elif channel == b"\x02":
            continue
        elif channel == b"\x03":
            raise QuarantineError("upstream_fetch_failed")
        else:
            raise QuarantineError("upstream_fetch_failed")
    if not bytes(pack).startswith(b"PACK"):
        raise QuarantineError("upstream_fetch_failed")
    return bytes(pack)


def _v2_headers(auth_header_value: str) -> dict[str, str]:
    """The bot credential is ONLY put on the upstream httpx requests; it is
    never passed to GateClient and never logged."""
    return {"Git-Protocol": "version=2",
            "Authorization": auth_header_value,
            "Content-Type": "application/x-git-upload-pack-request"}


def _advertisement_ok(advert: bytes) -> bool:
    """The protocol-v2 capability advertisement must offer fetch and ls-refs."""
    return b"fetch" in advert and b"ls-refs" in advert


def prime_from_upstream(client: GateClient, key: str, *, http, url: str,
                        auth_header_value: str, max_repo_bytes: int,
                        timeout: float, have_cap: int = 256) -> dict:
    """Steps (a)-(c) of the WIRE contract. `http` is an injected httpx client
    (MockTransport in tests); `auth_header_value` is built by the CALLER and
    only ever attached to the upstream requests (never to the GateClient).
    Fresh prime under 5 s is skipped by the caller (before this is called)."""
    # ssrf-ok: url comes from upstream_url() with host validated against stacks.git.upstream_host, never from request input
    info_url = url.rstrip("/") + "/info/refs"
    # ANY transport failure on the upstream hop fails CLOSED as
    # upstream_fetch_failed (the WIRE brief maps it to 503 quarantine_unavailable
    # and forwards nothing) - never an uncaught httpx error out of the route.
    # ANY transport failure on the upstream hop fails CLOSED as
    # upstream_fetch_failed (WIRE maps it to 503 quarantine_unavailable and
    # forwards nothing) - never an uncaught httpx error out of the route.
    try:
        adv = http.get(info_url, params={"service": "git-upload-pack"},
                       headers=_v2_headers(auth_header_value), timeout=timeout)
    except httpx.HTTPError:
        raise QuarantineError("upstream_fetch_failed") from None
    if adv.status_code != 200 or not _advertisement_ok(adv.content):
        raise QuarantineError("upstream_fetch_failed")
    rpc_url = url.rstrip("/") + "/git-upload-pack"
    try:
        ls = http.post(rpc_url, content=_build_ls_refs_request(),
                       headers=_v2_headers(auth_header_value), timeout=timeout)
    except httpx.HTTPError:
        raise QuarantineError("upstream_fetch_failed") from None
    if ls.status_code != 200:
        raise QuarantineError("upstream_fetch_failed")
    upstream_refs = parse_ls_refs(ls.content)
    # BOTH sides are keyed by the BRANCH name: the gate stores
    # refs/mod/upstream/heads/<branch>, the upstream reports refs/heads/<branch>.
    gate_refs = {k[len("refs/mod/upstream/heads/"):]: v
                 for k, v in client.tips(key).items()
                 if k.startswith("refs/mod/upstream/heads/")}
    branches = {name[len("refs/heads/"):]: sha
                for name, sha in upstream_refs.items()}
    wants = sorted({sha for sha in branches.values()
                    if sha not in set(gate_refs.values())})
    haves = sorted(set(gate_refs.values()))[:have_cap]
    if not wants:
        pack = b""
    else:
        try:
            fetch = http.post(rpc_url, content=build_fetch_request(wants, haves),
                              headers=_v2_headers(auth_header_value),
                              timeout=timeout)
        except httpx.HTTPError:
            raise QuarantineError("upstream_fetch_failed") from None
        if fetch.status_code != 200:
            raise QuarantineError("upstream_fetch_failed")
        pack = demux_fetch_response(fetch.content, max_repo_bytes)
    refs = {"refs/mod/upstream/heads/" + name: sha
            for name, sha in branches.items()}
    return client.prime(key, refs, pack, prune=True)


def _validated_base(url) -> str:
    """The gate URL comes from platform settings, never from a request.
    Validated ONCE (in the constructor): scheme http/https, non-empty host,
    no userinfo, no query/fragment, no path (the gate owns its paths).
    Checked on the RAW string: httpx.URL() percent-encodes some of these
    rather than refusing them, so a scheme-only sniff is not enough."""
    if not isinstance(url, str) or "@" in url or "?" in url or "#" in url:
        raise ValueError("bad_gate_key")
    scheme, sep, rest = url.partition("://")
    if scheme not in ("http", "https") or not sep or not rest:
        raise ValueError("bad_gate_key")
    host_and_rest = rest.split("/", 1)
    host = host_and_rest[0]
    if not host or len(host_and_rest) > 1 and host_and_rest[1]:
        raise ValueError("bad_gate_key")   # a path after the host is refused
    try:
        parsed = httpx.URL(url)
    except (TypeError, httpx.InvalidURL):
        raise ValueError("bad_gate_key") from None
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise ValueError("bad_gate_key")
    return str(parsed)


def _email_matches(pattern, email) -> bool:
    """C11: fnmatch.fnmatchcase(email.lower(), pattern.lower()). An empty or
    missing email NEVER matches; names are never matched."""
    if not pattern or not isinstance(email, str) or not email:
        return False
    return fnmatch.fnmatchcase(email.lower(), pattern.lower())


def _tips_of(commands) -> list[tuple[str, str]]:
    """The (ref, new) tips of the NON-delete commands only (dict OR Cmd)."""
    out = []
    for c in commands:
        if not _delete(c):
            out.append((str(_cmd_field(c, "ref") or ""),
                        str(_cmd_field(c, "new") or "")))
    return out


def evaluate_verdict(facts: dict, policy_repo, *, max_commits: int,
                     commands) -> QuarantineVerdict:
    """PURE policy decision over the gate's facts (no network, no DB).

    Order of the FIRST failure (binding): path_denied, pack_rejected,
    too_many_commits, merge_commit_not_allowed, author_mismatch,
    committer_mismatch. (path_denied and pack_rejected are mutually
    exclusive at the wire — the gate answers one or the other — the order
    only pins which wins should a frame ever carry both.)
    """
    tips = _tips_of(commands)
    if facts.get("error") == "path_denied":
        # 12-21.REPO-ACCESS-GRANTS (§4.5/§6): the gate refused the push's
        # changed paths against the grant path terms — a POLICY denial
        # (403 ref_denied, deny_reason path_denied), not a malformed pack.
        return QuarantineVerdict(False, "ref_denied", "path_denied", 0, tips)
    if not facts.get("ok", True) or facts.get("error") in ("pack_rejected",
                                                           "too_large"):
        return QuarantineVerdict(False, "malformed_push", "pack_rejected", 0,
                                 tips)
    commit_count = facts.get("commit_count")
    if facts.get("truncated") is True or (isinstance(commit_count, int)
                                          and commit_count > max_commits):
        return QuarantineVerdict(False, "ref_denied", "too_many_commits", 0,
                                 tips)
    commits = [c for c in (facts.get("commits") or []) if isinstance(c, dict)]
    pattern = getattr(policy_repo, "author_email_pattern", None)
    allow_merge = getattr(policy_repo, "allow_merge_commits", False)
    for c in commits:
        parents = c.get("parents", 1)
        if not isinstance(parents, int) and not isinstance(parents, bool):
            parents = int(parents) if str(parents).isdigit() else 1
        if parents >= 2 and not allow_merge:
            return QuarantineVerdict(False, "ref_denied",
                                     "merge_commit_not_allowed", 0, tips)
    if pattern:
        for c in commits:
            if not _email_matches(pattern, c.get("author_email")):
                return QuarantineVerdict(False, "ref_denied", "author_mismatch",
                                         0, tips)
        for c in commits:
            if not _email_matches(pattern, c.get("committer_email")):
                return QuarantineVerdict(False, "ref_denied",
                                         "committer_mismatch", 0, tips)
    return QuarantineVerdict(True, None, None, len(commits), tips)


def check_push(client: GateClient, stack_id: int, alias: str, pack: bytes,
               commands, policy_repo, *, max_pack_bytes: int,
               max_commits: int, timeout_seconds: int,
               path_scope: dict | None = None) -> QuarantineVerdict:
    """The whole API-side push check: delete-only pushes never call the gate;
    an oversized pack is refused BEFORE any gate call (QuarantineError
    "pack_too_large" — WIRE maps it to 413, it is not a verdict reason);
    otherwise ask the gate and judge the facts. QuarantineError propagates
    (fail closed). ``path_scope`` (12-21.REPO-ACCESS-GRANTS §6) rides to the
    gate frame ONLY when given — never drop it here: a caller that resolves
    grant path terms and does not forward them silently un-enforces them."""
    if not needs_check(commands):
        return QuarantineVerdict(True, None, None, 0, [])
    if len(pack) > max_pack_bytes:
        raise QuarantineError("pack_too_large")
    key = gate_key(stack_id, alias)
    facts = client.check(key, commands, pack, max_pack_bytes=max_pack_bytes,
                         max_commits=max_commits, timeout_seconds=timeout_seconds,
                         path_scope=path_scope)
    return evaluate_verdict(facts, policy_repo, max_commits=max_commits,
                            commands=commands)
