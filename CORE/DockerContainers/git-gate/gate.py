"""git-gate sidecar service (C12): the ONLY place MOD runs git.

Holds no policy, no credential, no network. Endpoints (JSON in/out, framed
bodies are application/x-mod-gate-frame: 4-byte big-endian N, N bytes of JSON,
then pack bytes):

  GET  /healthz                     -> {"ok","git","scratch_free_bytes"}
  GET  /v1/repos/{key}/tips         -> {"refs":{ref:sha},"primed_at":epoch|null}
  POST /v1/repos/{key}/prime        -> {"ok","objects","refs"}
  POST /v1/repos/{key}/check        -> {"ok","object_count","pack_bytes",
                                        "commit_count","truncated","commits","tips"}
     # 12-21.REPO-ACCESS-GRANTS (§6): the check frame may carry the OPTIONAL
     # grant path keys path_allow/path_deny (validated lists of literal path
     # prefixes). When present they bind EVERY new commit's changed paths —
     # each must fall inside path_allow (when non-empty) and outside
     # path_deny, or the check refuses with path_denied(422). Frames without
     # the keys behave exactly as before (an OLD API never sends them).

Errors are {"error": code} with codes unauthorized(401) bad_request(400) too_large(413)
pack_rejected(422) path_denied(422) repo_busy(429) timeout(504) scratch_full(507)
not_found(404) method_not_allowed(405). No git stderr, no path and no pack
content ever appears in a response or a log line.

AUTH (H-2 fix): every endpoint except GET /healthz requires header X-Gate-Key
equal to the secret read at start from the file named by env GATE_SECRET_FILE
(default /run/secrets/git_gate_key); compared with hmac.compare_digest; a
missing or wrong key is 401 with the generic body {"error":"unauthorized"} and
NO secret echo. The gate REFUSES TO START without that file unless
GATE_ALLOW_NO_AUTH=1 is set (tests set it). The key is never logged.
Bind address is env GATE_BIND (default 0.0.0.0: the compose network is internal).

Importable with NO side effects at import; run as a server with
`python3 gate.py` (listens GATE_BIND:8099); `--selftest` checks git exists.
"""
import hmac
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HARD_MAX_BODY = 256 * 1024 * 1024
DEFAULT_SECRET_FILE = "/run/secrets/git_gate_key"
KEY_HEADER = "X-Gate-Key"
SCRATCH = "/scratch"
LOCK_WAIT = 30
MAX_OUTPUT = 1024 * 1024
# 12-21.REPO-ACCESS-GRANTS (§3.4/§6): the frame path-key caps mirror the
# grants service exactly (its SCOPE_LIST_MAX / PATH_MAX_LEN).
PATH_MAX_ENTRIES = 50
PATH_MAX_LEN = 500
REQ_SOCKET_TIMEOUT = 300
GIT_FLAGS = [
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=",
    "-c", "core.symlinks=false",
    "-c", "transfer.fsckObjects=true",
    "-c", "protocol.allow=never",
    "-c", "gc.auto=0",
    "-c", "core.alternateRefsCommand=",
]
KEY_RE = re.compile(r"^[0-9]{1,12}-[a-z][a-z0-9_]{0,31}$")
OID_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
ZERO40 = "0" * 40
# Upstream branch names are whatever the remote has: the manager names agent branches with the Jira key and the request id
# (uppercase letters, e.g. agent/notes-SCRATCH-1211-R29eac9), and dots are legal too. A lowercase-only pattern made one such
# branch poison every later prime (400 bad_request -> push refused as quarantine_unavailable). Same alphabet as CHECK_REF_RE;
# valid_ref() still refuses "..", a leading "-", and control characters.
UP_REF_RE = re.compile(r"^refs/mod/upstream/[A-Za-z0-9._/-]{1,190}$")
CHECK_REF_RE = re.compile(r"^refs/[A-Za-z0-9._/-]{1,250}$")
_LOGGER = logging.getLogger("git-gate")


def read_gate_secret(secret_file=None):
    """The shared secret bytes-as-str, or None when the file is absent.

    The value is NEVER logged, never echoed in a response and never put in an
    exception message (only the PATH is named).
    """
    path = (secret_file or os.environ.get("GATE_SECRET_FILE")
            or DEFAULT_SECRET_FILE)
    try:
        with open(path, "r", encoding="ascii", errors="strict") as fh:
            secret = fh.read().strip()
    except (OSError, UnicodeError):
        return None
    return secret or None


def valid_key(key):
    return KEY_RE.match(key) is not None


def valid_oid(oid):
    return OID_RE.match(oid) is not None


def valid_ref(ref, pattern=CHECK_REF_RE):
    if (not isinstance(ref, str) or len(ref) > 256 or not pattern.match(ref)
            or ".." in ref or ref.startswith("-")
            or any(ord(c) < 32 or ord(c) == 127 for c in ref)):
        return False
    return True


# 12-21.REPO-ACCESS-GRANTS (§6): the path-prefix normalization and matcher —
# the grants service's rules (_normalize_path_prefix /
# _norm_path_patterns / _path_matches, design §3.4) mirrored ONE-for-ONE: the
# gate never trusts framing blindly, and a prefix the grants service accepts
# must normalize identically here (a divergence would refuse a legitimate
# grant, or worse, accept a hostile one).
def _norm_path_pattern(raw):
    """One literal path prefix -> the normalized str, or None (invalid):
    strip the surrounding '/', refuse empty, backslashes, control characters
    (ord < 32), '..' and '.'/empty segments, and the 500-char cap. LITERAL —
    no glob semantics in the matcher, so '*' is just a name."""
    if "\\" in raw or any(ord(c) < 32 for c in raw):
        return None
    p = raw.strip("/")
    if not p or len(p) > PATH_MAX_LEN:
        return None
    segs = p.split("/")
    if any(s == ".." or s in ("", ".") for s in segs):
        return None
    return p


def norm_path_list(value):
    """A frame path key -> the normalized prefix list, or None when the key
    is INVALID (bad type/entry -> the whole frame is a 400 bad_request like
    every other frame input). Mirrors the grants service's _norm_path_patterns:
    strip whitespace, skip empty entries, cap at PATH_MAX_ENTRIES. Absent,
    null or all-empty -> [] (unconstrained at that layer)."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > PATH_MAX_ENTRIES:
        return None
    out = []
    for item in value:
        if not isinstance(item, str):
            return None
        item = item.strip()
        if not item:
            continue
        p = _norm_path_pattern(item)
        if p is None:
            return None
        out.append(p)
    return out


def path_matches(path, prefix):
    """Literal prefix match (design §3.4): p == pat or p.startswith(pat+'/')."""
    return path == prefix or path.startswith(prefix + "/")


FRAME_HEAD_MAX = 4 + 65536


def parse_frame_head(head):
    """(json_dict, head_len) for the FIRST bytes of a frame body, or None.

    N <= 64 KiB, JSON object. The caller reads the pack bytes only AFTER the
    per-request size gate has run against the declared Content-Length (M-5).
    """
    if len(head) < 4:
        return None
    n = int.from_bytes(head[:4], "big")
    if n > 65536 or 4 + n > len(head):
        return None
    try:
        obj = json.loads(head[4:4 + n].decode("utf-8"))
    except (ValueError, UnicodeError):
        return None
    if not isinstance(obj, dict):
        return None
    return obj, 4 + n


def parse_frame(body):
    """(json_dict, pack_bytes) or None. N <= 64 KiB, JSON object."""
    parsed = parse_frame_head(body)
    if parsed is None:
        return None
    return parsed[0], body[parsed[1]:]


def clamp_max_pack(value):
    """A max_pack_bytes above HARD_MAX_BODY clamps to it (M-5)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return HARD_MAX_BODY
    return min(value, HARD_MAX_BODY)


def key_ok(supplied, secret):
    """Constant-time compare of the X-Gate-Key header against the secret."""
    if secret is None:
        return True
    if supplied is None:
        return False
    return hmac.compare_digest(supplied.encode("utf-8", "replace"),
                               secret.encode("utf-8", "replace"))


class GitRunner:
    """run(args, cwd, stdin, timeout, env_extra) -> (rc, out, err).

    Fixed GIT_FLAGS, scrubbed env, ulimit -t/-f/-n, new session, process-group
    kill on timeout, output capped at MAX_OUTPUT.
    """

    def run(self, args, cwd, stdin=b"", timeout=60, env_extra=None):
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "HOME": cwd,
            "LC_ALL": "C",
        }
        if env_extra:
            env.update(env_extra)
        # `sh -c script a b c` puts a in $0 (POSIX), so the ulimit values are
        # $1/$2 only after a placeholder; dash's ulimit takes ONE flag per call.
        script = ('ulimit -t "$1"; ulimit -f "$2"; ulimit -n 256; '
                  'shift 2; exec "$@"')
        argv = (["sh", "-c", script, "_", str(int(timeout) + 5), "524288",
                 "git"] + GIT_FLAGS + list(args))
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                start_new_session=True)
        try:
            out, err = proc.communicate(input=stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            return None, b"", b""
        return proc.returncode, out[:MAX_OUTPUT], err[:MAX_OUTPUT]


_LOCKS_TABLE_LOCK = threading.Lock()


def acquire_lock(locks, key, wait=LOCK_WAIT):
    with _LOCKS_TABLE_LOCK:
        lock = locks.setdefault(key, threading.Lock())
    return lock.acquire(timeout=wait), lock


class GateService:
    """Handlers take the scratch root as an argument (tests point it at a
    tmp dir; the server uses SCRATCH)."""

    def __init__(self, scratch=SCRATCH):
        self.scratch = scratch
        self.locks = {}

    def repos_root(self):
        return os.path.join(self.scratch, "repos")

    def tmp_root(self):
        return os.path.join(self.scratch, "tmp")

    def repo_path(self, key):
        return os.path.join(self.repos_root(), key)

    def handle_healthz(self):
        runner = GitRunner()
        rc, out, _ = runner.run(["--version"], cwd=self.scratch or "/tmp")
        if rc != 0:
            return {"ok": False, "git": "", "scratch_free_bytes": 0}
        free = shutil.disk_usage(self.scratch).free
        return {"ok": True, "git": out.decode("ascii", "replace").strip(),
               "scratch_free_bytes": free}

    def handle_tips(self, key):
        if not valid_key(key):
            return None
        repo = self.repo_path(key)
        if not os.path.isdir(repo):
            return {"refs": {}, "primed_at": None}
        refs = {}
        rc, out, _ = GitRunner().run(
            ["for-each-ref", "--format=%(refname)\t%(objectname)",
             "--", "refs/mod/upstream/"], cwd=repo)
        if rc != 0:
            return {"refs": {}, "primed_at": None}
        for line in out.decode("ascii", "replace").splitlines():
            parts = line.split("\t")
            if len(parts) == 2 and valid_ref(parts[0], UP_REF_RE) and valid_oid(parts[1]):
                refs[parts[0]] = parts[1]
        primed_at = None
        try:
            with open(os.path.join(repo, "gate-primed-at")) as fh:
                primed_at = int(fh.read().strip())
        except (OSError, ValueError):
            pass
        return {"refs": refs, "primed_at": primed_at}

    def handle_prime(self, key, frame, pack_bytes):
        if not valid_key(key):
            return None
        refs = frame.get("refs")
        prune = frame.get("prune", False)
        if (not isinstance(refs, dict) or not isinstance(prune, bool)
                or set(frame) - {"refs", "prune"}):
            return None
        for ref, sha in refs.items():
            if not valid_ref(ref, UP_REF_RE) or not valid_oid(sha):
                return None
        if len(pack_bytes) > HARD_MAX_BODY:
            return "too_large"
        if shutil.disk_usage(self.scratch).free < 2 * (len(pack_bytes) + 65536):
            return "scratch_full"
        repo = self.repo_path(key)
        runner = GitRunner()
        if not os.path.isdir(repo):
            rc, _, _ = runner.run(["init", "--bare", "--", repo],
                                  cwd=self.scratch, timeout=30)
            if rc != 0:
                return "bad_request"
        before = self._idx_set(repo)
        if pack_bytes:
            rc, _, _ = runner.run(["index-pack", "--stdin", "--strict"],
                                  cwd=repo, stdin=pack_bytes, timeout=120)
            if rc is None:
                return "timeout"
            if rc != 0:
                return "pack_rejected"
        new_idx = [p for p in self._idx_set(repo) if p not in before]
        objects = 0
        if new_idx:
            # `show-index` reads the .idx bytes on STDIN and prints one line
            # per object.
            try:
                with open(new_idx[0], "rb") as fh:
                    idx_bytes = fh.read()
            except OSError:
                idx_bytes = b""
            rc, out, _ = runner.run(["show-index"], cwd=repo,
                                    stdin=idx_bytes, timeout=30)
            if rc == 0:
                objects = len(out.decode("ascii", "replace").split("\n")) - 1
        for ref, sha in refs.items():
            rc, _, _ = runner.run(["cat-file", "-e", sha], cwd=repo, timeout=30)
            if rc != 0:
                return "bad_request"
            rc, _, _ = runner.run(["update-ref", ref, sha], cwd=repo, timeout=30)
            if rc != 0:
                return "bad_request"
        if prune:
            listed = set(refs)
            tips = self.handle_tips(key)
            for ref in tips["refs"]:
                if ref not in listed:
                    runner.run(["update-ref", "-d", ref], cwd=repo, timeout=30)
        with open(os.path.join(repo, "gate-primed-at"), "w") as fh:
            fh.write(str(int(time.time())))
        return {"ok": True, "objects": objects, "refs": len(refs)}

    def handle_check(self, key, frame, pack_bytes):
        if not valid_key(key):
            return None
        commands = frame.get("commands")
        max_commits = frame.get("max_commits", 1000)
        timeout_s = frame.get("timeout_seconds", 60)
        if (not isinstance(commands, list) or not commands or len(commands) > 256
                or not isinstance(max_commits, int) or not isinstance(timeout_s, int)
                or max_commits < 1 or max_commits > 100000
                or timeout_s < 1 or timeout_s > 300
                or set(frame) - {"commands", "max_pack_bytes", "max_commits",
                                 "timeout_seconds", "path_allow",
                                 "path_deny"}):
            return None
        # 12-21.REPO-ACCESS-GRANTS (§6): the OPTIONAL grant path terms. The
        # gate validates them like every other frame input — a malformed key
        # is a 400 bad_request, never a silent pass. Absent/null/empty ->
        # unconstrained (the frame behaves exactly as before).
        path_allow = norm_path_list(frame.get("path_allow"))
        path_deny = norm_path_list(frame.get("path_deny"))
        if path_allow is None or path_deny is None:
            return None
        for cmd in commands:
            if not isinstance(cmd, dict) or set(cmd) != {"old", "new", "ref"}:
                return None
            if not valid_ref(cmd["ref"]):
                return None
            for side in ("old", "new"):
                if not valid_oid(cmd[side]):
                    return None
        # M-5: max_pack above HARD_MAX_BODY clamps to it; the declared-length
        # gate in the handler already refused anything over
        # min(HARD_MAX_BODY, max_pack + 64 KiB) BEFORE the body was read.
        max_pack = clamp_max_pack(frame.get("max_pack_bytes", HARD_MAX_BODY))
        if len(pack_bytes) > max_pack + 65536:
            return "too_large"
        if shutil.disk_usage(self.scratch).free < 2 * (len(pack_bytes) + 65536):
            return "scratch_full"
        repo = self.repo_path(key)
        if not os.path.isdir(repo):
            return "bad_request"
        tmp = os.path.join(self.tmp_root(), str(uuid.uuid4()))
        runner = GitRunner()
        rc, _, _ = runner.run(["init", "--bare", "--", tmp], cwd=self.scratch,
                              timeout=30)
        if rc is None or rc != 0:
            return "bad_request"
        before_idx = self._idx_set(tmp)
        try:
            with open(os.path.join(tmp, "objects", "info", "alternates"), "w") as fh:
                fh.write(os.path.join(repo, "objects") + "\n")
            if pack_bytes:
                rc, _, _ = runner.run(["index-pack", "--stdin", "--fix-thin",
                                       "--strict"],
                                      cwd=tmp, stdin=pack_bytes, timeout=timeout_s)
                if rc is None:
                    return "timeout"
                if rc != 0:
                    return "pack_rejected"
            tips = self.handle_tips(key)
            primed_tips = [sha for sha in tips["refs"].values() if valid_oid(sha)]
            new_commits = []
            truncated = False
            for cmd in commands:
                if cmd["new"] == ZERO40:
                    continue
                lines = ["^" + sha for sha in primed_tips] + [cmd["new"]]
                stdin = ("\n".join(lines) + "\n").encode()
                rc, out, _ = runner.run(
                    ["rev-list", "--max-count=%d" % (max_commits + 1),
                     "--stdin"],
                    cwd=tmp, stdin=stdin, timeout=timeout_s)
                if rc is None:
                    return "timeout"
                if rc != 0:
                    return "pack_rejected"
                shas = out.decode("ascii", "replace").split()
                if len(shas) > max_commits:
                    truncated = True
                    shas = shas[:max_commits]
                new_commits.extend(shas)
            # 12-21.REPO-ACCESS-GRANTS (§6): the grant path terms bind every
            # NEW commit's changed paths — deny absolute, allow constraining,
            # literal prefix match (the grants service's matcher, mirrored).
            # -m walks a merge commit against EACH parent: a plain diff-tree
            # outputs NOTHING for a merge, so conflict-resolution content
            # ("evil merge") would slip through; --root sees root commits; -z
            # keeps paths raw (no C-quoting, no newline ambiguity). ONE call
            # per commit: diff-tree does not walk a LIST of commits (verified
            # on git 2.43 — a batch only diffs the last one).
            if (path_allow or path_deny) and new_commits:
                walked = set()
                for sha in new_commits:
                    if sha in walked:
                        continue
                    walked.add(sha)
                    rc, out, _ = runner.run(
                        ["diff-tree", "-z", "--no-commit-id", "--name-only",
                         "-r", "-m", "--root", sha],
                        cwd=tmp, timeout=timeout_s)
                    if rc is None:
                        return "timeout"
                    if rc != 0:
                        return "pack_rejected"
                    if len(out) == MAX_OUTPUT:
                        # The walk hit the 1 MiB output cap: the path list
                        # may be INCOMPLETE and a violation could hide beyond
                        # it -> fail CLOSED (refuse; never pass a push whose
                        # changed paths cannot be seen in full).
                        return "pack_rejected"
                    for bpath in out.split(b"\x00"):
                        if not bpath:
                            continue
                        path = bpath.decode("utf-8", "replace")
                        if any(path_matches(path, d) for d in path_deny):
                            return "path_denied"
                        if path_allow and not any(
                                path_matches(path, a) for a in path_allow):
                            return "path_denied"
            commits = []
            if new_commits:
                stdin = ("\n".join(new_commits) + "\n").encode()
                rc, out, _ = runner.run(
                    ["log", "--no-walk=unsorted", "--stdin",
                     "--format=%H%x00%ae%x00%ce%x00%P%x00"],
                    cwd=tmp, stdin=stdin, timeout=timeout_s)
                if rc is None:
                    return "timeout"
                if rc != 0:
                    return "pack_rejected"
                for line in out.decode("ascii", "replace").splitlines():
                    f = line.split("\x00")
                    if len(f) >= 4:
                        parents = f[3].split()
                        commits.append({"sha": f[0],
                                        "author_email": f[1],
                                        "committer_email": f[2],
                                        "parents": len(parents)})
            object_count = 0
            for idx in self._idx_set(tmp) - before_idx:
                try:
                    with open(idx, "rb") as fh:
                        idx_bytes = fh.read()
                except OSError:
                    idx_bytes = b""
                rc, out, _ = runner.run(["show-index"], cwd=tmp,
                                        stdin=idx_bytes, timeout=30)
                if rc == 0:
                    object_count += max(
                        0, len(out.decode("ascii", "replace").split("\n")) - 1)
            return {"ok": True, "object_count": object_count,
                    "pack_bytes": len(pack_bytes),
                    "commit_count": len(new_commits),
                    "truncated": truncated,
                    "commits": commits,
                    "tips": [{"ref": c["ref"], "new": c["new"]}
                             for c in commands]}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _idx_set(self, repo):
        packdir = os.path.join(repo, "objects", "pack")
        try:
            return {os.path.join(packdir, f)
                    for f in os.listdir(packdir) if f.endswith(".idx")}
        except OSError:
            return set()


class Handler(BaseHTTPRequestHandler):
    """HTTP routing for GateService; `gate` is bound by make_server's subclass."""

    gate = None
    secret = None
    socket_timeout = REQ_SOCKET_TIMEOUT

    def _send(self, code, payload):
        body = json.dumps(payload).encode("ascii")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _declared_length(self):
        """Content-Length as an int, or None when it is absent or unparseable.

        A chunked body (no Content-Length) is rejected: the size gate needs the
        declared length to answer 413 BEFORE any of the body is buffered (M-5).
        """
        raw = self.headers.get("Content-Length")
        if raw is None or self.headers.get("Transfer-Encoding"):
            return None
        try:
            length = int(raw)
        except ValueError:
            return None
        return length if length >= 0 else None

    def _read_exact(self, count):
        data = b""
        while len(data) < count:
            chunk = self.rfile.read(count - len(data))
            if not chunk:
                break
            data += chunk
        return data

    def _read_frame_body(self):
        """(frame_dict, pack_bytes) | "too_large" | None (bad request).

        M-5: only the 4-byte length prefix and the JSON head (<= 64 KiB) are
        read before the size gate; the declared Content-Length is checked
        against min(HARD_MAX_BODY, clamp(max_pack_bytes) + 64 KiB) BEFORE any
        pack byte is buffered. A body with no Content-Length (chunked) is
        refused outright: its size cannot be gated.
        """
        length = self._declared_length()
        if length is None:
            return None
        if length > HARD_MAX_BODY:
            return "too_large"
        prefix = self._read_exact(4) if length >= 4 else b""
        if len(prefix) < 4:
            return None
        n = int.from_bytes(prefix, "big")
        if n > 65536 or 4 + n > length:
            return None
        head = prefix + self._read_exact(n)
        parsed = parse_frame_head(head)
        if parsed is None:
            return None
        frame = parsed[0]
        cap = min(HARD_MAX_BODY,
                  clamp_max_pack(frame.get("max_pack_bytes",
                                           HARD_MAX_BODY)) + 65536)
        if length > cap:
            return "too_large"
        pack = b""
        if length > 4 + n:
            pack = self._read_exact(length - 4 - n)
        return frame, pack

    def log_message(self, fmt, *args):
        """Suppressed: the stdlib would write the request line to stderr (a log).
        One line per request comes from _LOGGER only and carries no header."""
        return

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def _dispatch(self, method):
        started = time.time()
        if self.path != "/healthz" and not key_ok(
                self.headers.get(KEY_HEADER), self.secret):
            # 401 with a generic body; the key is never echoed and never logged.
            code, payload, key, op = 401, {"error": "unauthorized"}, "-", "-"
        else:
            code, payload, key, op = self._route(method, self.path)
        self._send(code, payload)
        ms = int((time.time() - started) * 1000)
        _LOGGER.info("%s %s %s %dms", key, op, code, ms)

    def _route(self, method, path):
        if path == "/healthz":
            if method != "GET":
                return 405, {"error": "method_not_allowed"}, "-", "healthz"
            return 200, self.gate.handle_healthz(), "-", "healthz"
        m = re.match(r"^/v1/repos/([^/]+)/(tips|prime|check)$", path)
        if not m:
            return 404, {"error": "not_found"}, "-", "-"
        key, op = m.group(1), m.group(2)
        if not valid_key(key):
            return 400, {"error": "bad_request"}, key, op
        want = "GET" if op == "tips" else "POST"
        if method != want:
            return 405, {"error": "method_not_allowed"}, key, op
        ok, lock = acquire_lock(self.gate.locks, key)
        if not ok:
            return 429, {"error": "repo_busy"}, key, op
        try:
            if op == "tips":
                return 200, self.gate.handle_tips(key), key, op
            parsed = self._read_frame_body()
            if parsed == "too_large":
                return 413, {"error": "too_large"}, key, op
            if parsed is None:
                return 400, {"error": "bad_request"}, key, op
            frame, pack = parsed
            if op == "prime":
                res = self.gate.handle_prime(key, frame, pack)
            else:
                res = self.gate.handle_check(key, frame, pack)
            if res is None:
                return 400, {"error": "bad_request"}, key, op
            if isinstance(res, str):
                codes = {"too_large": 413, "scratch_full": 507,
                         "pack_rejected": 422, "path_denied": 422,
                         "bad_request": 400, "timeout": 504}
                return codes.get(res, 400), {"error": res}, key, op
            return 200, res, key, op
        finally:
            if ok:
                lock.release()


def make_server(scratch=SCRATCH, port=8099, secret=None, bind=None):
    gate = GateService(scratch=scratch)

    class BoundHandler(Handler):
        pass

    BoundHandler.gate = gate
    BoundHandler.secret = secret
    host = bind if bind is not None else os.environ.get("GATE_BIND") or "0.0.0.0"
    server = ThreadingHTTPServer((host, port), BoundHandler)
    server.socket_timeout = REQ_SOCKET_TIMEOUT
    return server


def resolve_startup_secret():
    """(secret, bind) for a real run: refuses to start with no key file unless
    GATE_ALLOW_NO_AUTH=1 says the unauthenticated mode is deliberate."""
    secret = read_gate_secret()
    if secret is None:
        if os.environ.get("GATE_ALLOW_NO_AUTH") != "1":
            raise SystemExit(
                "git-gate: no key file at %s (set GATE_SECRET_FILE, or "
                "GATE_ALLOW_NO_AUTH=1 to run unauthenticated)"
                % os.environ.get("GATE_SECRET_FILE", DEFAULT_SECRET_FILE))
        return None, os.environ.get("GATE_BIND") or "0.0.0.0"
    return secret, os.environ.get("GATE_BIND") or "0.0.0.0"


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        rc, out, _ = GitRunner().run(["--version"], cwd="/tmp")
        if rc == 0:
            print(out.decode("ascii", "replace").strip())
            return 0
        return 1
    secret, bind = resolve_startup_secret()
    server = make_server(secret=secret, bind=bind)
    signal.signal(signal.SIGTERM, _graceful_stop(server))
    server.serve_forever()


def _graceful_stop(server):
    def _stop(_signum, _frame):
        server.shutdown()

    return _stop


if __name__ == "__main__":
    main()
