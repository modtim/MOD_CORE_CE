# Changelog

All notable changes to MOD Core Community Edition (CE) are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [1.1.5] - 2026-12-29

### Changed

- The update script no longer stops partway through, leaving the platform drained, when the worker helper's permission step fails. It logs a warning and carries on.
- The host-exec paths used by the installer and the update script can be overridden with environment variables. The defaults are unchanged.
- The Plan's concurrent-process limit and the license widget show "no limit" in this edition instead of a huge number.

### Fixed

- A fresh install no longer stops right after the deployment-mode question, and no longer stops on an unset variable in the domain setup step.
- The encrypted store service no longer points at a temporary install folder, so it keeps working after a reboot.
- The identity token is kept across a reboot and a restore redeploy.
- Sending email in this edition no longer fails with "message too large" on every message: a size, recipient or attachment limit of 0 now means no limit.
- Audit records for very long request paths are no longer lost. The event name column is wider and one bad record can no longer drop the whole batch.

### Preview

- Dorothy (Chat) and Scarecrow (Agents) are in preview in this release. They are new, they change often, and things will break. Do not rely on them for work you cannot redo, and expect rough edges and breaking changes between releases.

## [1.1.4] - 2026-12-07

### Upgrade note

An existing CE install that upgrades to 1.1.4 must run the OpenBao policy upgrade once for per-install worker signing to start: `docker compose -p mod-core-ce run --rm openbao-init`, using the break-glass pair (or an operator token if the install has no break-glass file). The install keeps running without it. Until then `GET /v1/release/pubkey` answers 404 "no release signing key provisioned". After the step, the key appears about a minute after the upgrade settles. A fresh install needs nothing.

### Added

- An app can send several services of one stack to path prefixes under one address (for example `/api` to one service and `/` to another). The Register App form has an "Add more services (advanced)" link for this, and the one-service form works as before. In this edition the addresses are stored but not served, because the app edge is not part of it.
- Saving an app now checks its target: an unknown service name is refused with the list of real services, and an undeclared port or a service with no published port gives a warning on the app.
- Saving a stack's compose file now checks the apps that point at it. A save that renames or removes a service an app uses is refused and names those apps, instead of failing later when the app is opened. To save anyway, add `force_app_retarget=true`; those apps then fail until you point them at a service that exists.
- Calls to a stack can use WebSocket, including stacks that run on remote workers.
- The worker's disk cleanup can also find leftover anonymous Docker volumes (64-character names that nothing uses and that are older than 24 hours). It only reports the count and size by default; turn on `worker.cleanup_reclaim` to let it remove them. Named, compose, stack and keep-labelled volumes are never touched.
- Embeddings and rerank routes accept the answer shape that vLLM returns as well as the TEI shape.
- Worker updates are now signed by your own install. The first time the manager starts it makes its own update-signing key pair (the private half stays in OpenBao and only the embedded worker uses it), signs the worker binary, and serves the public key at `GET /v1/release/pubkey`. Each remote worker pins the first key it is offered and checks every self-update against it. Existing installs get the key after the OpenBao policies are re-applied once (see the upgrade note below). Signed key rotation over the heartbeat arrives in 1.1.5.

### Changed

- An app with no app edge no longer shows a green "active" status. It shows "App routing needs the app edge, which is not part of this edition; this address is not served."
- When a stack runs several models, a model route now picks the service that serves the model you asked for instead of the first service.
- An upgrade that keeps an old `.env` now adds the public API address (`MOD_PUBLIC_API_URL`), so `/.well-known/mod-configuration` reports a web address after the upgrade too.
- A model that is bound to the node builder but asleep now counts as configured, so a fresh install no longer stops script, git and Dockerfile builds with "wizard_llm_not_configured". The message now offers two actions: use a model on one of your stacks, or use your own endpoint or cloud key.

### Fixed

- A first install by a regular account no longer fails at start with a confusing missing-path error for the git-gate key: the one `sudo` line the installer prints now creates it too, and the installer checks it before starting and says exactly what to run if it is still missing.
- The installer now warns (without changing anything) when the computer still holds stopped MOD containers or encrypted storage from an earlier install, and lists the safe choices.
- Two machines of the same hardware type no longer overwrite each other's GPU card id, which made about one stack deploy in seven fail with "unknown device".
- Keep-warm: a run that arrives just after the idle window no longer makes the next runs cold for two minutes, and a full warm pool is handled as a normal limit rather than a failure.
- Keep-warm: the warm pool folder is now writable by images whose data folder belongs to a non-root user, so those images are reused instead of being discarded after every call.
- Merge requests created through the git broker now use the branch name (Gitea refuses a commit id there), and only "no commits between" is reported as nothing to merge; other errors show a clear message.
- Merging through the git broker now retries when Gitea answers 405 while it is still checking whether the merge is possible, and shows the reason Gitea gave if the merge is refused. The merge result is also still recorded in the audit log on installs where an existing audit entry cannot be updated.
- A route on a prefix such as `/api` now also answers the bare `/api` address instead of falling through to the root route.
- `/.well-known/mod-configuration` reported the old version number; it now reports 1.1.4.

## [1.1.3] - 2026-12-03

### Added

- Apps can list and download the contents of files inside their allowed folders, using their app key.
- Keep-warm daemon mode (off by default): a node can keep a long-lived server running inside its warm container instead of starting fresh for each call. The node author must declare the node stateless, name the server command and may add a reset command that runs after every call. A tenant admin must also switch on worker.warm_daemon_enabled, in addition to worker.warm_pool_enabled. A daemon container never serves another tenant, its files are wiped and verified empty between calls, and it is stopped if the server dies or a call leaves extra processes running. Process memory is kept between calls, so only enable it for nodes you trust to keep no per-call data.
- Apps can run a bulk access check and read each file's effective access, combining folder, team, role and group rights.
- Apps receive webhook events when permissions or files change, so revoked access reaches them quickly.
- A one-call install bundle creates an app's nodes, workflow versions and scope together.
- Apps can register and share their own nodes; these capabilities are off until an admin turns them on.
- Runs started on behalf of a person carry that person's verified identity, which nodes can read.
- Apps can look up users and groups in their tenant's directory by subject or email.
- Apps can sign users in with a device login (the Keycloak device authorization grant), enabled per app.
- The LLM chat endpoint now requires authentication, and the LLM API adds embeddings and rerank routes.
- The knowledge-base vector store's data volume is encrypted at rest.
- Traffic between stacks and the API can use TLS on the internal network; it is off by default.
- Two different accounts never share a GPU card.
- The sandbox node image now includes git, so read-only git commands work inside sandbox nodes.

### Fixed

- Workflow export nodes no longer fail with an authorization error when run-time variables are passed into the workflow.
- Remote workers can now run export nodes without requiring the manager's Docker network.

## [1.1.2] - 2026-12-01

Fix release over 1.1.0, plus the brokered-git and on-behalf-of routes, which are
present but off for every stack until it is opted in. The 1.1.1 content ships
under this number.

### 1.1.2 additions

- Every node task now records its outputs, and a node set to grouped mode runs one task per group instead of one per input file.
- Three views: User, DevOps and SysAdmin. Pick yours in Settings, on the new View tab. A view only hides items; it never removes access. The default is User for everybody, and each person's choice is their own.
- You can always read your own run results and logs, including when you only have permission to run the workflow.
- RAG Input and RAG Export nodes are now available in the Workflow Builder.
- The knowledge base works out of the box: the install now includes its vector store (Qdrant), and its key is created on first run.
- The run view shows the result of a Stack Service Call node.
- The sign-in page now says that too many wrong passwords locks sign-in for 15 minutes, and what to do about it.

### Added

- Brokered git credentials: a persistent stack can hold its own git credential, and the API gained a smart-HTTP git proxy, a token mint, a push check and a merge endpoint, plus per-stack git-policy endpoints. A stack's git policy is default deny, so nothing is reachable for a stack until a tenant admin opts that stack in and sets a policy.
- Git runs in their own container: a git-gate sidecar service holds only git and a small HTTP service, reachable only from inside the install over an internal-only network, and authenticated by a key file. The API image itself carries no git.
- Runs on behalf of a person: a persistent stack can start a workflow run as one of its callers, and each stack can carry a caller-identity configuration with a mandatory, non-empty allowlist of the workflows a caller may run. Off until a stack opts in.
- Platform settings gained the stacks-group controls for the above: on/off, rate and size limits, upstream and gate addresses, source-network check, and quarantine mode.
- A reference copy of the git credential helper and its gitconfig snippet ships in the API docs, so a tenant can wire a stack's git client to the broker.
- A tunable check of Docker's address pools against your LAN: `scripts/check-docker-pools.sh` reports which subnets are taken, how many slots are still free, and prints the `default-address-pools` JSON to merge. Tunables: `MOD_LAN_RANGES` (your LAN ranges, for those reachable only through a router), `MOD_DOCKER_POOL_BASE` (the base to suggest), `MOD_SKIP_DOCKER_POOL_CHECK` (set to 1 to skip the block in the install output).

- Keep-warm containers (off by default): a node can opt in to keep its container running between calls. The measured saving is about 0.15 s for a trivial node and about 3 s for heavy start-up nodes.
  To turn it on, set the node's warm_policy flag and have a tenant admin switch on worker.warm_pool_enabled.

### Changed

- One version number now covers every component: the API, Dashboard, Worker, docs and Helm chart all read v1.1.2.
- Compose image tags now default to `latest`; a release install still pins images through `CE_IMAGE_TAG`.
- The seed stack's model-call node names its outputs `response.txt` and `result.json` (with a JSON schema) instead of one `output.txt`.
- The Apps page reads the edge setting only where a platform admin can see it, so no red error line appears for other signed-in users.

### Fixed

- Command-line sign-in (`mod-cli`) works on Keycloak 26.3: the server now keeps the sign-in proof key for the device flow, so no client change is needed.
- A run's progress counter no longer stalls below 100% when some nodes finish inside the API; the run shows "Done" with every node counted.
- The Logs tab, the message-bus trigger dialog and the docs no longer mention Redis settings that do not apply to the Community Edition.
- The Dashboard file preview panel now appears right away instead of waiting for a capability check that could hold the view back.
- The alert-rate setting is hidden in the Community Edition.
- The node output cache now matches earlier work on every input file, not just the first one, and a cache hit replays all of the matched run's outputs (each with its name and position) instead of only the first; two identical output files from one task are kept as separate records.
- A saved workflow step that does not record its batch mode now follows the mode set on the node's definition, and cost estimates use the same rule, so grouped and per-file nodes behave as defined.
- A stack call whose upstream aborted now returns a server error instead of an empty success, so a truncated reply is never read as a complete one.
- A failed run now reports why: its status carries a redacted `error_message` (up to 500 characters).
- The Logs tab no longer re-asks for the priority of a workflow that has been deleted; one lookup per dead row per session, then it stops.
- The Dashboard no longer tries to load a manifest that only exists in the paid tree, so no missing-file line appears in the browser console.
- Run previews and the run detail page no longer fail with a server error for runs that call a stack, and signed-in users can download run outputs and assets again after a routing change had refused them.

### Security

- A Bearer API key now acts as its owner and applies the same external-user check as other sign-ins.
- File content routes now enforce the file's permission, so a signed-in user can no longer read file content they are not allowed to see.
- The git-gate sidecar sits on an internal-only network (no external egress, no published port, reachable only by container name), keeps its key in a file owned by uid 10001 with mode 0400, and runs read-only with no capabilities; the API image carries no git, so no other container in the install can run it.

### Known limits

The git routes ship in 1.1.2 and are off for every stack until a tenant admin opts
that stack in and sets a policy; the limits below apply to a stack that has
enabled its git policy.

- Merge evidence names a stack, a repository alias and the current branch head,
  not a person: the merge endpoint accepts the author-check evidence of any
  successful push to the same stack, repository and commit. Attributing a merge
  to the person who pushed the commit is the caller's responsibility; the merge
  audit row records who requested the merge.
- The source-network check on brokered git calls ships in audit mode: it records
  where each request comes from and refuses none. It only starts refusing a
  call that did not arrive from a stack-class source once the
  `stacks.git.source_check` setting is switched to enforce.
- The push author check is on by default, but a platform admin can switch it
  off (`stacks.git.quarantine_mode` = off), which skips the author check for
  every push on that install.
- A push that only deletes refs carries no commit to check, so it never reaches
  the author check; deletes are refused by the repository policy unless the
  admin sets `allow_delete` for that repository.

### Upgrade notes

- Upgrading from 1.1.0: the install now declares a git-gate service and a key file, so `scripts/first-run-secrets.sh` must be re-run once as root before `docker compose up`; without it compose refuses to start. The key lives at `/var/lib/mod/git-gate-key`, owned by uid 10001, mode 0400, and its value is never printed and never written to `.env`.
- The install guide gained a section on Docker address pools and your LAN, including `scripts/check-docker-pools.sh` and its tunables, for hosts where Docker's default pools touch a LAN range.

## [1.1.0] - 2026-11-26

Faster runs, keep-warm containers, and a round of fixes over 1.0.2. One version number now covers every component.

### Added

- Faster task runs: fewer helper containers per task, the size probe moved off the critical path, and cached worker tokens. A trivial node measured a median of about 2.7 s start to finish on a test host.
- Keep-warm containers: a node can opt in to a warm container that is wiped and verified empty between calls.
- Per-run secret bindings: a run can bind named secrets to its own variables.
- Command-line sign-in: a public `mod-cli` client with device-authorization login.
- Stack calls over the mesh: signed per-call claims, a relay, and a default-deny ACL.
- Priority class: the Dashboard and Workflow Builder show a chip for high and interactive priority, and a run can carry a priority class through the API.

### Fixed

- Restarting a run no longer fails with a server error.
- Output rows are no longer lost when a duplicate cache key rolled back the session.
- A finished run no longer flickers from failed to completed.
- The Workflow Builder priority lookup sends its sign-in token, and a rate-limit response no longer signs you out of the Dashboard.
- Apps follow a stack service when a redeploy moves its published port.
- Helper containers run with a locked-down profile (no network, no capabilities, read-only root).
- The GPU memory scrub between accounts now runs and keeps a free-memory reserve.
- The output-scan check no longer silently skips because of a missing `/v1` prefix.
- The `mod-cli` and `mod-mobile` sign-in clients keep the `sub` claim and are never re-enabled once an admin disabled them.
- `/v1/version` is reachable without signing in.

## [1.0.2] - 2026-11-24

Bug-fix release over 1.0.1.

### Fixed

- Apps: installing an app again after removing it no longer fails with a server error; the removed app and its service user are revived.
- Workflow import: a failed import now shows a plain reason instead of a bare server error, and the Workflow Builder import dialog shows it.
- Workflow Builder: it works when its API address is given without the `/v1` suffix in `MOD_API_URL`.
- Worker: GPU detection fills the card name and memory for Intel Arc cards, so heartbeats carry `gpu_name` and `gpu_vram_mb`.

### Added

- The served worker installer prints a plain-words report of other MOD installs found on the host before enrolling. Report only: nothing is stopped or removed.

## [1.0.1] - 2026-11-23

Bug-fix release over 1.0.0, the "Oz" first public release.

### Fixed

- Model cache: a fresh install no longer shows an S3 AccessDenied error; the cache service is (re)created after the install's storage credentials exist.
- Platform health probe: the sidecar probe retries once on a slow Docker socket listing instead of reporting the stack unhealthy.
- Managers: the bootstrap bundle and self-config routes are now covered by tests.
- Docs: the sealed-mode docs page compiles in the docs image.
- Release tooling: publish.sh can stamp an image tag different from the git release tag.

### Changed

- The CE tree no longer contains any Burst to MOD Cloud code (CE never used it); the installer step for it is removed.
- Wording corrected where it implied the images were already signed: cosign signatures are added by digest after release.

## [1.0.0] - 2026-11-20

First public release of MOD Core Community Edition by Mod Tech Labs Inc.

### Highlights

- Self-hosted MOD Core stack that starts after one command, `./scripts/install.sh` (it runs `scripts/first-run-secrets.sh`, which calls `scripts/first-run-sidecar.sh` itself; `first-run-openbao-init.sh` runs as the openbao-init container entrypoint).
- Visual workflow builder (WorkflowBuilder) for composing and running node pipelines.
- Dashboard for runs, deployments and account settings, signed in through Keycloak single sign-on.
- Go worker that executes containerized nodes and reports results back to the API.
- Random infrastructure credentials generated on first run; no shared default passwords.
- Secrets held in OpenBao, with S3-compatible object storage provided by versitygw (Apache-2.0).
- Memory profiles (small, medium, large) chosen automatically from the RAM the stack can see.
- A guide to generating an SBOM for the images you run.

### What's included

Seventeen compose services start by default: twelve long-running and five one-shot jobs (openbao-init, keycloak-admin-init, mod-migrate, db-owner-repair, ce-node-repair):

- PostgreSQL 17 (application database) and a separate PostgreSQL 17 for Keycloak
- Valkey 8 (cache and pub/sub)
- versitygw (S3-compatible object storage)
- OpenBao, plus its one-shot init job
- Keycloak 26 (authentication), plus its one-shot admin-init job
- API (FastAPI)
- Worker (Go)
- Dashboard
- WorkflowBuilder

### Requirements

- Docker with Docker Compose.
- At least 4 GB RAM and 2 CPU cores (the `small` profile).
- At least 20 GiB free disk; the first install downloads about 9 GB of images.

### Install

Follow the three install steps in [README.md](README.md#-from-download-to-running-in-three-steps).

### Components

See [docs/sbom.md](docs/sbom.md) to generate an SBOM for the images you run.

### Known issues

- WorkflowBuilder may ask for a second login after you sign in to the Dashboard. [remove if fixed before tag]
- The first image pull can take tens of minutes on a slow connection.
- Hosts below 4 GB RAM or 2 CPUs are not supported.

### License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
Copyright Mod Tech Labs Inc.

### Security contact

Report vulnerabilities to admin@modtechlabs.com. Please do not open a public
issue for a security problem. See [SECURITY.md](SECURITY.md).
