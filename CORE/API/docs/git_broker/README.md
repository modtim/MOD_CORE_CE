# MOD git broker: the worker-side credential helper

Reference implementation of the worker half of **brokered git credentials**
(design option B2). The MOD API is a git smart-HTTP proxy; the worker holds
**no git credential at all**. When git needs one, this helper exchanges the
stack identity token for a MOD-signed token valid for at most 120 s, and
git uses it against the broker URL. The real Gitea credential stays in the
tenant vault and is read by the API per request.

This directory is the reference copy only. The copy that runs lives in the
worker image (installed as `/usr/local/bin/mod-git-credential`); it is not
built or shipped from here.

## Files

| File | What |
|---|---|
| `mod-git-credential` | POSIX sh + curl + sed credential helper (no bashisms, no temp files, no command tracing) |
| `gitconfig.snippet` | the four git config settings for the worker image |
| `README.md` | this page |

## Install (worker image)

```
copy  CORE/API/docs/git_broker/mod-git-credential  ->  /usr/local/bin/mod-git-credential
chmod 755 /usr/local/bin/mod-git-credential
# append the settings from gitconfig.snippet to /etc/gitconfig
```

`credential.useHttpPath=true` is REQUIRED: the helper derives `stack_id` and
`alias` from the URL PATH, so without it a path-less host-only credential query
makes the helper refuse (`mod-git-credential: broker answered 404 stack_not_found`
or `could not read Username`) and git fails before it ever reaches the broker.

Clone the broker URL, never the git host:

```
git clone "$MOD_API_URL/v1/stacks/<stack_id>/git/<alias>.git"
```

## Environment the helper needs

| Var | Meaning |
|---|---|
| `MOD_API_URL` | the API base URL as seen from inside the stack (injected by stack identity; default `http://api:80`). Must be http/https with no credentials and no path. |
| `MOD_IDENTITY_TOKEN_FILE` | path of the stack identity token file (injected by stack identity). The helper reads it, never prints it. If stack identity injected nothing, the helper fails with one line and git fails. |

## Exact behaviour (what the tests pin)

- Git calls the helper with `get`, `store` or `erase`. `store` and `erase`
  read stdin and do nothing: the helper **never writes or caches** a
  credential, so nothing lands in `.git/config`, `~/.git-credentials` or a
  temp file.
- `get` reads `protocol=`, `host=`, `path=` lines from stdin.
- It answers **only** when `protocol` and `host[:port]` equal those of
  `MOD_API_URL` and `path` matches
  `^v1/stacks/[0-9]+/git/[a-z][a-z0-9_]{0,31}\.git$`. Anything else: exit 1
  without contacting anything. That is the anti-exfiltration rule: agent
  code cannot make the helper send the identity token to another host.
- It validates `MOD_IDENTITY_TOKEN_FILE`: set, a regular readable file,
  non-empty, one line, characters only `[A-Za-z0-9._-]`; otherwise exit 1
  `mod-git-credential: identity token file invalid`. The final line does **not**
  need a trailing newline: the platform writes `/run/mod-identity/mod_identity_token`
  without one (FIX-HELPER-TOKEN-NO-NEWLINE-1130 - POSIX `read` returns status 1
  at EOF without a newline, which rejected every real stack token).
- It POSTs the JSON object `{"repo":"<alias>","op":"push"}` to
  `<MOD_API_URL>/v1/stacks/<stack_id>/git/token` with
  `Content-Type: application/json` (the route body model `GitTokenIn` is a
  JSON object; a form-encoded body 422s with `model_attributes_type`) and
  the identity token as a `Bearer` header. Both headers are handed to curl
  through `curl -K -` on stdin, the body through `--data-binary`: neither
  the token nor the body ever appears in argv, in a temp file, or in any log.
- On `403` with `detail=git_policy_denied` and `reason=write_not_allowed`
  it retries once with `op":"fetch"`. Any other non-2xx: exit 1.
- On success it prints exactly two lines and nothing else:
  `username=mod` and `password=<broker token>`.
- On any error it prints ONE line to stderr, built only from the broker's
  `detail`/`reason` words (characters outside `[A-Za-z0-9_ -]` stripped):
  `mod-git-credential: broker answered <status> <detail>[ <reason>]`, or
  `mod-git-credential: broker unreachable`. Neither token is ever printed.

## The op fallback rule, and why

The token carries an `op` claim: `fetch` or `push`. A `fetch` token is
accepted only on upload-pack; a `push` token is accepted on upload-pack
**and** receive-pack. Git cannot tell the helper which service it is about
to call, so the helper always asks for `push` first and falls back to
`fetch` only when the broker says writes are not allowed. A read-only stack
therefore still clones: it gets a `fetch` token on the second attempt.

## What the broker enforces (server side, briefs 1-4)

- Per-stack policy in `persistent_stacks.caller_identity_config["git_broker"]`,
  default deny, changed only by the tenant admin
  (`PUT /v1/stacks/<stack_id>/git-policy`, audited old/new). Revocation is
  instant: set `enabled: false`.
- Repo alias allow-list; the upstream URL is built only from the policy
  plus the `stacks.git.upstream_host` setting, never from request input.
- Branch allow/deny on the push command list (`branch_deny` wins over
  `branch_allow`); no deletes, no tags, no force (a `force: true` policy
  is refused at PUT time in this release).
- `author_email_pattern` is a **GLOB** (matched with `fnmatch`), NOT a regex:
  `*@example.com` (any author on that domain), `devuser@*` (one author,
  any domain), `*-dev@example.com` (a name prefix). A pattern that looks
  like a regex (`^`, `$`, `\`, `(`, `)`, `|`, `+`, `{`, `}`) is refused at the
  policy PUT with `author_email_pattern is a glob such as *@example.com, not a
  regex` — a regex used to be stored silently and then refused EVERY push with
  `author_mismatch` (FIX-GIT-BROKER-PUSH-1129 F-3).
- Size caps (`stacks.git.max_push_bytes`, `stacks.git.max_response_bytes`),
  rate (`stacks.git.rate_per_min_per_stack`) and concurrency
  (`stacks.git.max_concurrent_per_stack`) limits.
- Every token is single-use per call class: at most 2 `info/refs` uses and
  6 RPC uses per minted token, burned in `stack_git_token_uses`; a replay
  is a 401.
- Audit on every outcome: `stack_git_token` (every mint attempt),
  `stack_git_op` (every proxied operation), `stack_git_policy_set`. Details
  carry ids, aliases, refnames, sizes and deny reasons - never a token,
  header or credential. Audit is FAIL CLOSED: if the audit write fails the
  route refuses with 503 `git_audit_unavailable`.

Reading the audit: look up the three event names above in the API's audit
log (the same place every other stack/OBO event is recorded) and read the
`details` of each row - `result`, `deny_reason`, `refs`, `bytes_in`,
`bytes_out`, `jti`, `remote_ip_class`.

## What it does NOT do

- It does **not** hide the ability to push. Agent code inside the container
  can read the identity token file and ask the broker for whatever the
  policy allows; the helper only widens nothing. The enforceable boundary is
  the policy, not the helper.
- Force-push is stopped by the proxy's ref rules only as far as the push
  command shows it; the real guarantee is Gitea branch protection
  (`enable_force_push=false`) on `main` and on the allowed branches.
- Authorship is **not** enforced in this release (slice 2: quarantine +
  author/committer pattern + merge step). `author_email_pattern` and
  `merge` are stored but inert.
- On CE the egress allow-list is only a record (stack egress enforcement is
  paid), so the worker may still reach the git host directly by network
  unless its compose restricts it. It still holds **no git credential**, so
  a direct reach gets nothing it can authenticate with.
- The helper cannot tell a human-driven push from an agent-driven one; both
  hold the same file. Only the policy differs.

## Troubleshooting: broker codes

| Code | HTTP | Meaning / what to do |
|---|---|---|
| `Invalid credentials` | 401 | token bad, expired, replayed or wrong type: the helper mints a fresh one; a stale manual replay is refused by design |
| `identity_wrong_stack` | 403 | an identity token of another stack on this path |
| `git_disabled` | 403 | circuit breaker `stacks.git.enabled` is false |
| `git_policy_denied` + reason | 403 | `policy_disabled`, `alias_unknown`, `read_not_allowed`, `write_not_allowed`, `op_not_allowed` |
| `ref_denied` + reason | 403 | `branch_not_allowed`, `branch_denied`, `delete_not_allowed`, `tag_not_allowed`, `force_not_allowed`, `non_branch_ref` |
| `stack_not_found` | 404 | unknown stack id (also a foreign tenant's stack: no existence oracle) |
| `malformed_push` | 400 | receive-pack command section unparsable, over 64 KiB, a push-cert, or an invalid refname |
| `push_too_large` / `request_too_large` | 413 | over `max_push_bytes` / an oversized upload-pack request |
| (body invalid) | 422 | bad request body |
| `git_rate_limited` / `git_concurrency_limited` | 429 | per-stack rate or concurrency limit hit: back off |
| `upstream_git_unavailable` | 502 | the git host is down or 5xx: retry |
| `git_broker_not_configured` | 503 | `stacks.git.upstream_host` empty (the CE default) or the tenant vault secret `git_broker_<alias>` missing/unreadable: an admin must set it; the broker never falls back to anything |
| `git_audit_unavailable` | 503 | the audit write failed: fail closed, nothing forwarded |

