<!-- GENERATED from RELEASE-NOTES.tmpl by open-core/render_presentation.py: edit the template or docs/assets/presentation.config.yaml, then re-render. -->
# MOD Core CE 1.1.4

MOD Core CE is the free, open source edition of MOD Core. Build workflows and run them on your own hardware, on your CPUs by default.

![MOD Core CE 1.1.4: Every Machine You Own, Working As One](docs/images/ce-banner.svg)

[![Version](https://img.shields.io/badge/version-v1.1.4-blue.svg)](./CHANGELOG.md) [![Apache-2.0](https://img.shields.io/badge/Apache--2.0-green.svg)](./NOTICE) [![Self-hosted](https://img.shields.io/badge/self--hosted-your%20machines-informational.svg)](./README.md)

> **The "Oz" Release.** Every Machine You Own, Working As One. The first public release of the free, open source edition of MOD Core: build workflows on a visual canvas and run them on the computers you already own. Your data lives on machines you own and MOD sends no telemetry. The full release page text is [docs/release-body-v1.0.0.md](./docs/release-body-v1.0.0.md).

This page is the **v1.1.4** release of MOD Core CE. It lets one app send several services of a stack to path prefixes, makes the node builder work on a fresh install, can report leftover worker volumes, and fixes several model-route, keep-warm and upgrade problems. Your data stays on your machines, and MOD sends no telemetry. Older releases are listed in [CHANGELOG.md](./CHANGELOG.md).

## 🚀 What's New

- An app can send several services of one stack to path prefixes under one address (for example `/api` to one service and `/` to another). The Register App form has an "Add more services (advanced)" link for this, and the one-service form works as before. In this edition the addresses are stored but not served, because the app edge is not part of it.
- Saving an app now checks its target: an unknown service name is refused with the list of real services, and an undeclared port or a service with no published port gives a warning on the app.
- Saving a stack's compose file now checks the apps that point at it. A save that renames or removes a service an app uses is refused and names those apps; add `force_app_retarget=true` to save anyway.
- Calls to a stack can use WebSocket, including stacks that run on remote workers.
- The worker's disk cleanup can also find leftover anonymous Docker volumes (64-character names that nothing uses and that are older than 24 hours). It only reports the count and size by default; turn on `worker.cleanup_reclaim` to let it remove them. Named, compose, stack and keep-labelled volumes are never touched.
- Embeddings and rerank routes accept the answer shape that vLLM returns as well as the TEI shape.
- Worker updates are signed by your own install. The manager makes its own update-signing key on first start (the private half stays in OpenBao and only the embedded worker uses it), and `GET /v1/release/pubkey` returns the public key. Remote workers pin the first key they are offered and verify every self-update against it. Existing installs get the key once the OpenBao policies are re-applied on upgrade.
- An app with no app edge no longer shows a green "active" status; it says its address is not served in this edition.
- When a stack runs several models, a model route picks the service that serves the model you asked for.
- A model that is bound to the node builder but asleep now counts as configured, so a fresh install no longer stops script, git and Dockerfile builds with "wizard_llm_not_configured".

## ⚠️ Upgrading Notes

No breaking API changes are listed for 1.1.4. **One step is needed on an existing install:** run the OpenBao policy upgrade once for per-install worker signing to start: `docker compose -p mod-core-ce run --rm openbao-init`, with the break-glass pair (or an operator token if the install has no break-glass file). The install keeps running without it; until then `GET /v1/release/pubkey` answers 404 "no release signing key provisioned", and after the step the key appears about a minute after the upgrade settles. A fresh install needs nothing. An upgrade that keeps an old `.env` also adds the public API address (`MOD_PUBLIC_API_URL`) for you. Coming from 1.1.2 or older, see "Upgrading" below.

---

## 🛠 Changelog

<details>
<summary><b>🐛 Bug Fixes (Click to expand)</b></summary>

- Two machines of the same hardware type no longer overwrite each other's GPU card id, which made about one stack deploy in seven fail with "unknown device".
- Keep-warm: a run that arrives just after the idle window no longer makes the next runs cold for two minutes, a full warm pool is handled as a normal limit, and the warm pool folder is writable by images whose data folder belongs to a non-root user.
- Merge requests created through the git broker use the branch name, and only "no commits between" is reported as nothing to merge.
- Merging through the git broker retries when Gitea answers 405 while it checks whether the merge is possible, and the merge result is still recorded in the audit log where an existing entry cannot be updated.
- A route on a prefix such as `/api` also answers the bare `/api` address.
- `/.well-known/mod-configuration` reported the old version number; it now reports 1.1.4.

</details>

<details>
<summary><b>⚙️ Under the Hood</b></summary>

- Images are published to `ghcr.io/modtim`; Apache-2.0; see [docs/sbom.md](./docs/sbom.md) to generate an SBOM for the images you run.
- How releases are drafted and published: [docs/releasing.md](./docs/releasing.md).

</details>

---

## Highlights

<!-- Each line's source: overlay/CHANGELOG.md "### Highlights" (lines 12-19 area). -->
- Self-hosted MOD Core stack that starts after one first-run script, `scripts/first-run-secrets.sh` (CHANGELOG.md highlight 1), or with `./scripts/install.sh`.
- Visual workflow builder (WorkflowBuilder) for composing and running node pipelines (CHANGELOG.md highlight 2).
- Dashboard for runs, deployments and account settings, signed in through Keycloak single sign-on (CHANGELOG.md highlight 3).
- Go worker that executes containerized nodes and reports results back to the API (CHANGELOG.md highlight 4).
- Random infrastructure credentials generated on first run; no shared default passwords (CHANGELOG.md highlight 5).
- Secrets held in OpenBao, with S3-compatible object storage provided by versitygw (Apache-2.0) (CHANGELOG.md highlight 6).
- Memory profiles (small, medium, large) chosen automatically from the RAM the stack can see (CHANGELOG.md highlight 7).
- A guide to generating an SBOM for the images you run ([docs/sbom.md](./docs/sbom.md)).
- No seat, worker, concurrent-run or storage limits from the product's own licensing; no API rate limit and no workflow checkpoint quota by default; only request-size and abuse guards remain (an install holds one tenant) (docs/community-vs-paid.md, "Why the split").

## Install

```bash
git clone https://github.com/modtim/MOD_CORE_CE.git
cd MOD_CORE_CE
./scripts/install.sh
```

With no flag the installer detects this computer's network address and opens
MOD to it (one printed notice); on a terminal it asks "Open this install to other
computers on your network? [Y/n]". `--no-lan` keeps MOD on this computer only
(scripts/install.sh header). `--yes` takes the same default. On a first install the
script can stop and print one `sudo bash ...` line for the encrypted-storage
folders: run it, then run the installer again. A first run usually takes 10-20
minutes (several GB of images), longer on a slow connection.
Prerequisites and the manual steps are in [README.md](./README.md) and [docs/install-guide.md](./docs/install-guide.md).

## What is included

Nineteen compose services start by default on a default install (the node
builder is on from day 1): twelve long-running, the builder pair (`buildkitd-net`,
`buildkitd`) and five one-shot jobs which exit when done. Seventeen start if you
turn the node builder off. They are: PostgreSQL 17 for the app (`postgres-app`)
and a separate PostgreSQL 17 for Keycloak (`keycloak-db`), Valkey 8 (`redis`),
mailpit (local SMTP relay), versitygw, OpenBao with its one-shot init job,
Keycloak 26 with its one-shot admin-init job, the API (FastAPI), the Worker
(Go), the Dashboard, the docs site (`mod-docs`) and the WorkflowBuilder; the
five one-shot jobs are `openbao-init`, `keycloak-admin-init`, `mod-migrate`,
`db-owner-repair` and `ce-node-repair`.

## Components

See [docs/sbom.md](./docs/sbom.md) for how to generate an SBOM for the images you run.

## Known limits

- App addresses, including the several-services-per-app routes, are stored but not served in this edition because the app edge is not part of it.
- Remote workers on older agents need a one-time reinstall of the agent to move to 1.1.4. From 1.1.4 worker updates are signed by your own install, and each worker pins the first signing key it is offered, so install workers over a network you trust. Signed key rotation over the heartbeat arrives in 1.1.5.
- Keep-warm gives no speedup on trivial images.
- On an install reached only by IP address, apps get no web address of their own.
- Nodes run on CPU only by default; GPU workers are supported: AMD, Intel and NVIDIA GPUs work on Linux and under WSL2 ([docs/operations.md](./docs/operations.md), "GPU"). macOS workers are a development path.
- The Topology tab and the Field - Capture area are not in the Community Edition.
- Basic audio and RAG nodes are not in the seeded node list ([docs/community-vs-paid.md](./docs/community-vs-paid.md)).
- Some service containers run as root inside their containers. The compose file sets user 0 for the mod-worker, openbao-init, openbao-unseal, openbao-data-perms and registry-init services. The MOD-built dashboard, docs-site, buildkit-fw, valkey-enc, versitygw-enc, qdrant-enc, video-converter-h264 and ffmpeg_cpu-h264 images set no USER in their Dockerfiles and build on nginx, alpine or debian bases, which default to root, so they also run as root. Images built by MOD use the tag in CE_IMAGE_TAG. In this release the compose file's default for that tag is the release's build tag (a `head-<commit>` tag, not `latest`); setting CE_IMAGE_TAG overrides it. MOD-built images are not pinned by digest by default: their tags are release-specific, and you can pin a digest yourself. Third-party images in the compose file are digest-pinned.
- The break-glass OpenBao AppRole pair never expires (`secret_id_ttl=0`, no use limit), so setup can log in again at any time; each login token is capped at 15 minutes and revoked at the end of the run. A CE install holds one tenant, and some first-run steps pass secrets on the command line (visible in `ps`).
- The Docker socket policy proxy is off by default (worker.docker_proxy_mode in platform settings), so the platform's own task containers that need a Docker daemon (system build nodes, the ImageBuilder, the Trivy image scan and the hardware benchmark) use the raw socket and no policy runs; nodes and stacks you author cannot request the socket. Arming report mode routes those calls through the proxy, which logs what the policy would deny and forwards every request; enforce mode rejects requests that bind host paths on a deny list, add capabilities outside an allowlist, or call Docker API endpoints outside an allowlist.
- Bursting to your own cloud account (Balloon Cloud) is a preview: only a static page check exists, no end-to-end run is recorded.
- MOD is designed to support programme requirements, not certified: it is not certified against any standard.

## Upgrading

Upgrading from 1.1.3: pull the new images and restart (a re-run of `scripts/install.sh` keeps your existing values; an old `.env` gets `MOD_PUBLIC_API_URL` added), then run `docker compose -p mod-core-ce run --rm openbao-init` once, with the break-glass pair (or an operator token if the install has no break-glass file), so per-install worker signing can start. The install keeps running without that step.

Upgrading from 1.1.2 or older: re-run `scripts/first-run-secrets.sh` once as root before `docker compose up`; it creates the internal-TLS material the new `api-tls` service needs, and a re-run keeps your existing values. The knowledge-base store now lives in an encrypted folder (`QDRANT_CIPHER_PATH`, default `/var/lib/mod/qdrant-ciphertext`) and the new store does not read the old volume, so knowledge-base content from 1.1.2 is not carried over: re-index it after upgrading.

See [docs/operations.md](./docs/operations.md) and the upgrade notes in
[docs/install-guide.md](./docs/install-guide.md) (a re-run keeps your existing values).

## License

Apache License 2.0, see [LICENSE](./LICENSE) and [NOTICE](./NOTICE). Trademark
wording: see [TRADEMARK.md](./TRADEMARK.md).

Full changelog, including the 1.1.2, 1.1.0 and 1.0.x history: [CHANGELOG.md](./CHANGELOG.md).
