---
sidebar_position: 47.5
slug: /security/public-signing-key
title: MOD Release Signing Key
description: The per-install worker update signing key
---

# MOD Release Signing Key

Each Community Edition install makes its own worker update-signing key on first start. There is no shared MOD key to download: the key that matters is the one on your manager.

- **Algorithm.** ECDSA over P-256. A signature is the base64 of the ASN.1 DER signature over the binary, stored beside the binary as `mod-worker-{os}-{arch}.sig`.
- **Where it lives.** The private half is in your OpenBao at `secret/release-signer/cosign` and is readable only by the API and the embedded worker. The public half is copied to `secret/release-signer/pub`. If your OpenBao is sealed or not ready when the API starts, the API retries in the background until the key exists.
- **Read the public key.** `GET /v1/release/pubkey` on your manager returns the PEM text, with no login needed. It answers 404 until the key exists.
- **Fingerprint.** The lowercase hex SHA-256 of the DER SubjectPublicKeyInfo encoding of that public key. Compare it between the manager and a worker to confirm they hold the same key.
- **Remote workers.** A worker pins the first key its manager offers (trust on first use) and verifies every self-update against it. See [Verifying MOD Release Signatures](/security/release-signatures).

Install workers over a network you trust, because the first key a worker is offered is the one it keeps. Signed key rotation over the heartbeat arrives in v1.1.5.
