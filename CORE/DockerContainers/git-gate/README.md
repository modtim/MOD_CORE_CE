# git-gate — the git sidecar (C12)

Owner decision 11-28: **git runs in a SEPARATE CONTAINER, never in the API
image.** This directory builds that container: `Dockerfile` + `gate.py`
(Python stdlib `ThreadingHTTPServer`) + this README. The API never starts
git itself; it calls this service over the internal-only `git-gate-net`
network at setting `stacks.git.gate_url` (default `http://git-gate:8099`).

## What it is

A tiny HTTP service that runs `git` on pack streams the API hands it. It
reports FACTS only and knows NO policy: patterns, merge rules and caps are
decided in the API (`services/stack_git_quarantine.py` evaluates the verdict
from the facts this service returns). Since 12-21.REPO-ACCESS-GRANTS the
/check frame may ALSO carry resolved grant PATH terms for the gate to bind —
the one delegated enforcement (Endpoints below).

## Endpoints

JSON in/out except the framed bodies. A frame is `application/x-mod-gate-frame`:
4-byte big-endian N, N bytes of JSON, then the pack bytes. Errors are
`{"error": code}` — never git stderr, never a path, never pack content.

| Method | Path | Body / result |
|---|---|---|
| GET | `/healthz` | `{"ok": true, "git": "<git --version>", "scratch_free_bytes": n}` |
| GET | `/v1/repos/{key}/tips` | `{"refs": {"<refname>": "<sha>"}, "primed_at": <epoch s>\|null}` — unknown key = empty refs, nothing created |
| POST | `/v1/repos/{key}/prime` | frame: `{"refs": {"refs/mod/upstream/heads/<name>": "<sha>"}, "prune": bool}` + COMPLETE pack -> `{"ok": true, "objects": n, "refs": m}`; `index-pack --stdin --strict`, `cat-file -e` every sha, `update-ref` each, prune unlisted when asked |
| POST | `/v1/repos/{key}/check` | frame: `{"commands": [{"old","new","ref"}], "max_pack_bytes", "max_commits", "timeout_seconds", "path_allow"?, "path_deny"?}` + the pushed (thin) pack -> `{"ok": true, "object_count", "pack_bytes", "commit_count", "truncated", "commits": [{"sha","author_email","committer_email","parents"}], "tips": [{"ref","new"}]}`; a per-request temp repo under `/scratch/tmp/<uuid4>` whose `objects/info/alternates` points at the primed repo — pushed objects NEVER enter the primed repo; temp repo removed in `finally`. The OPTIONAL `path_allow`/`path_deny` keys (12-21.REPO-ACCESS-GRANTS §6) carry the resolved grant path terms: every new commit's changed paths (one `diff-tree -z -m --root` per commit — merges against EACH parent, roots included) must fall inside `path_allow` when non-empty and outside `path_deny`, else the check refuses `422 path_denied`; a malformed key is `400` like any other frame input, and a walk whose output hits the 1 MiB cap fails closed (`422 pack_rejected`: completeness unprovable) |

Error codes: `401 unauthorized` (missing or wrong `X-Gate-Key`; body is exactly
`{"error":"unauthorized"}`, the secret is never echoed), `400 bad_request` (bad key/frame/oid,
or a body with no `Content-Length`), `413 too_large` (declared Content-Length over
`min(HARD_MAX_BODY 256 MiB, clamp(max_pack_bytes) + 64 KiB)`, refused BEFORE the pack
bytes are read — only the 4-byte frame prefix and the <=64 KiB JSON head are touched
first), `422 pack_rejected` (`index-pack`/fsck refused: hostile, truncated
or unparsable pack; ALSO a path walk that hit the output cap — the changed
paths could not be seen in full, so the push fails closed), `422 path_denied`
(the grant path terms on the frame were violated — a push whose changed paths
left an allow set or touched a deny prefix; the API maps it to a 403 ref_denied
with the grant context audited), `429 repo_busy` (per-key lock not free within 30 s),
`504 timeout` (process group killed), `507 scratch_full` (free space under 2x the
body), `404 not_found`, `405 method_not_allowed`. A `max_pack_bytes` above
`HARD_MAX_BODY` clamps to `HARD_MAX_BODY`; a chunked body (no `Content-Length`)
is rejected with `400` because its size cannot be gated.

`key` is `<stack_id>-<alias>` (`^[0-9]{1,12}-[a-z][a-z0-9_]{0,31}$`), used as a
path component only after validation; oids `^[0-9a-f]{40}([0-9a-f]{24})?$`;
refnames validated, never passed as option-like argv.

## Authentication (H-2)

The gate listens on `GATE_BIND` (env; default `0.0.0.0` — the compose service
attaches it to the internal-only `git-gate-net` with no gateway, so the bind
address is not the trust boundary; the shared secret is). Every endpoint EXCEPT
`GET /healthz` requires header `X-Gate-Key` equal to the secret:

- the secret is read ONCE at start from the file named by env `GATE_SECRET_FILE`
  (default `/run/secrets/git_gate_key`; compose mounts it as a Docker secret);
- compared with `hmac.compare_digest` (constant time);
- a missing or wrong key is `401 {"error":"unauthorized"}` — a generic body,
  no echo of the supplied key, and the request never reaches routing (no repo
  is created, no lock is taken, no body is read);
- the secret is NEVER logged, never echoed in a response, never named in an
  error message (only the file PATH is);
- the gate REFUSES TO START when the key file is missing, unless `GATE_ALLOW_NO_AUTH=1`
  says the unauthenticated mode is deliberate (the test suite sets it, or passes
  `secret=` to `make_server` directly).

The API-side client (`services/stack_git_broker.py`) sends the header; it reads
the same secret from its own side. That client change is a separate brief
(GIT-BROKER-QUARANTINE-1128).

## Threat model

The attacker is a stack that holds a valid push token and uploads a hostile
pack (git pack parsing is a classic attack surface). The blast radius is THIS
container only: no DB, no vault, no MOD secrets, no env of any kind, tmpfs
scratch, uid 10001, `read_only`, `cap_drop [ALL]`, `pids_limit`, `mem_limit`,
internal network without a gateway, and no network helper binaries at all
(`git-remote-*`/`git-http-*` deleted at build time). Every git call runs with
fixed flags (`core.hooksPath=/dev/null`, `core.fsmonitor=`, `core.symlinks=false`,
`transfer.fsckObjects=true`, `protocol.allow=never`, `gc.auto=0`,
`core.alternateRefsCommand=`), env ONLY `{PATH, GIT_CONFIG_NOSYSTEM=1,
GIT_CONFIG_GLOBAL=/dev/null, GIT_TERMINAL_PROMPT=0, HOME=<temp>, LC_ALL=C}`,
`ulimit -t/-f/-n`, `start_new_session` and a hard process-group kill at the
request timeout. Logging is one line per request (`key op status ms`) and
NOTHING else.

## What the gate does NOT do

- No policy of its own (the API decides; the gate reports facts). The ONE
  delegated exception (12-21.REPO-ACCESS-GRANTS §6): the check frame may carry
  resolved grant PATH terms (`path_allow`/`path_deny`) and the gate binds them
  against the pushed commits' changed paths — the gate still knows no repos,
  no grants, no stacks, and refuses (`path_denied`) or passes; the judgement
  stays with the API.
- No credential, no fetch: it never talks to a git server. Upstream priming is
  done by the API (Git protocol v2 with the bot credential), which POSTs the
  pack here (`WIRE` brief).
- No network, ever (see above).

## Running the tests

`CORE/API/tests/test_git_gate_service.py` loads `gate.py` with importlib from
this directory and starts the service IN-PROCESS on `127.0.0.1:0` with the
scratch root pointed at a tmp dir (function argument, never env). Real git on
the harness host; no docker. Run through the lane harness:
`<test harness> pytest tests/test_git_gate_service.py -p no:warnings --tb=line`.

## Building and smoke-testing the image

The one allowed build (harness VM, never the laptop): rsync this directory to
`mod-core-work/<slot>/git-gate/`, `docker build -t mcw-<slot>-gate .`, run it
with the compose hardening flags (`--read-only --user 10001:10001 --cap-drop ALL
--network none --tmpfs ...` plus the compose's `no-new-privileges:true`
hardening), then
`docker exec ... python3 /app/gate.py --selftest` (prints the git version),
prove no `git-remote-*`/`git-http-*` survive, prove `--network none` blocks a
socket, and answer `/healthz`. Mount a test key file read-only
(`-v <dir>/git_gate_key:/run/secrets/git_gate_key:ro`) so the gate starts
without `GATE_ALLOW_NO_AUTH`, then prove `/healthz` answers WITHOUT the header
and `/v1/repos/1-a/tips` WITHOUT the header is `401`. Remove the image and
container at the end.
