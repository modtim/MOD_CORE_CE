---
sidebar_position: 0
slug: /whats-new
title: What's New
description: What changed in MOD Core Community Edition 1.1.4, in plain language.
dashboard_route: '#changelog'
---

# What's new in 1.1.4

Released 2026-12-07. This page lists what changed in this release. It is the same text as the
`CHANGELOG.md` file that ships with MOD Core CE. You can also open **What's New** in the
dashboard sidebar.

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

- Two machines of the same hardware type no longer overwrite each other's GPU card id, which made about one stack deploy in seven fail with "unknown device".
- Keep-warm: a run that arrives just after the idle window no longer makes the next runs cold for two minutes, and a full warm pool is handled as a normal limit rather than a failure.
- Keep-warm: the warm pool folder is now writable by images whose data folder belongs to a non-root user, so those images are reused instead of being discarded after every call.
- Merge requests created through the git broker now use the branch name (Gitea refuses a commit id there), and only "no commits between" is reported as nothing to merge; other errors show a clear message.
- Merging through the git broker now retries when Gitea answers 405 while it is still checking whether the merge is possible, and shows the reason Gitea gave if the merge is refused. The merge result is also still recorded in the audit log on installs where an existing audit entry cannot be updated.
- A route on a prefix such as `/api` now also answers the bare `/api` address instead of falling through to the root route.
- `/.well-known/mod-configuration` reported the old version number; it now reports 1.1.4.

## Older releases

Older releases are listed in `CHANGELOG.md` in the repository root.
