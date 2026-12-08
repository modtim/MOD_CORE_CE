---
sidebar_position: 48
slug: /security/release-signatures
title: Verifying MOD Release Signatures
description: Release image signing status and per-install worker update signing
---

# Verifying MOD Release Signatures

Community Edition release images are **not signed**, and no image signatures or provenance attestations are published. Pull images by digest from a registry you trust, or build them from source with the dev-build override (see the install guide). To list the components in an image, see the [SBOM guide](https://github.com/modtim/MOD_CORE_CE/blob/main/docs/sbom.md).

## Per-install worker signing

Worker updates are different: from v1.1.4 they are signed by your own install.

Each platform makes its own update-signing key pair on first start. The private half is generated and kept in OpenBao, and it never leaves it. Only the embedded worker on the manager signs worker binaries; no other worker can generate, rotate, or sign keys. Remote workers hold only the public half: the manager offers it in the heartbeat, and each worker pins it on first use. A manager that is too old to offer a key makes the worker keep using the public key compiled into its binary. A worker built with the placeholder key cannot verify updates, so it cannot self-update and must be reinstalled once from the manager's install script.

Before it swaps binaries, a worker downloads the new binary and its detached signature (`GET /workers/download/{os}/{arch}.sig`) and checks it against the key it pinned. A missing, undecodable, or wrong signature stops the update and the worker keeps running the version it has.

To read the fingerprint, call `GET /v1/release/pubkey` on the manager. The fingerprint is the SHA-256 of the DER-encoded public key. Matching fingerprints on two sides confirm that they hold the same key. See [MOD Release Signing Key](/security/public-signing-key).

In plain words: a remote worker trusts the first signing key it is offered, so install workers over a network you trust. Changing the key later by a signed handover arrives in v1.1.5.
