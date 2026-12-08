# Curated MOD base images

Platform-wide floor that tenant Dockerfile/Git/Script-mode nodes must
`FROM` (enforced by `CORE/API/utils/node_admission.py` against
`CORE/API/config/base_image_allowlist.json`). Each base:

1. `FROM` a pinned upstream vendor tag.
2. `apt-get upgrade` / `apk upgrade` baked in at build time so security
   patches land nightly via the rebuild DAG (Layer 4), not per-tenant.
3. Ends with `USER mod` (uid `10001`), never root.
4. No `HEALTHCHECK` — tenant nodes declare their own.
5. Standard working directory `/app`, input `/data/input/`, output
   `/data/output/`.

## Variants

Image refs are public: `ghcr.io/modtim/base-<name>:<tag>`, anonymously
pullable. The published list is `PUBLISHED_IMAGES` in this directory; the
14 rows below match it one for one.

Publish state through 1.1.3 (BASEFIX 1.1.4): the public base images are
**linux/amd64 only** (even the rows marked `multi` in `PUBLISHED_IMAGES`) and
**unsigned** (`publish_base_images.py --skip-signing`). Signing is optional in
that script; a signed push needs `COSIGN_KEY`.

| Dir                            | Image ref                                                            | Purpose                      |
|--------------------------------|----------------------------------------------------------------------|------------------------------|
| `python-3.11`                  | `ghcr.io/modtim/base-python:3.11`                   | Default Python workloads     |
| `python-3.12`                  | `ghcr.io/modtim/base-python:3.12`                   | Python 3.12                  |
| `node-20`                      | `ghcr.io/modtim/base-node:20`                       | Node 20 (LTS)                |
| `node-22`                      | `ghcr.io/modtim/base-node:22`                       | Node 22                      |
| `go-1.22`                      | `ghcr.io/modtim/base-go:1.22`                       | Go toolchain                 |
| `rust-1.78`                    | `ghcr.io/modtim/base-rust:1.78`                     | Rust toolchain               |
| `java-21`                      | `ghcr.io/modtim/base-java:21`                       | JDK 21                       |
| `cuda-12.4-python3.11`         | `ghcr.io/modtim/base-cuda:12.4-python3.11`          | NVIDIA CUDA + Python         |
| `rocm-6.1-python3.11`          | `ghcr.io/modtim/base-rocm:6.1-python3.11`           | AMD ROCm + Python            |
| `intel-xpu-2025.0`             | `ghcr.io/modtim/base-intel-xpu:2025.0`              | Intel oneAPI / Level Zero    |
| `npu-openvino-2025`            | `ghcr.io/modtim/base-npu:openvino-2025`             | OpenVINO NPU runtime         |
| `alpine-3.19`                  | `ghcr.io/modtim/base-alpine:3.19`                   | Minimal (shell scripts)      |
| `distroless-python-3.11`       | `ghcr.io/modtim/base-distroless-python:3.11`        | Minimal Python (no apt)      |
| `distroless-node-20`           | `ghcr.io/modtim/base-distroless-node:20`            | Minimal Node (no apt)        |

## Publishing multi-arch base images

`publish-multiarch.sh` builds `python-3.12` (and the other CPU-tier variants in
`build-and-push.sh`) for `linux/amd64` + `linux/arm64` with buildx as ONE
manifest-list index, verifies the amd64 image before pushing (git present,
Python 3.12.x, uid 10001), and then signs the index BY DIGEST. Example:

    ./publish-multiarch.sh --image python-3.12 --registry ghcr.io/modtim \
        --namespace modtim --tag-suffix none --publish

Dry-run is the default: it prints the buildx, verification, cosign, inspect
and anonymous-pull commands and has zero side effects. Push requires
`--publish`, and `--publish` without `COSIGN_KEY` exits 6 with the unsigned
refusal ("nothing was pushed") - an unsigned base image is never published.
`COSIGN_KEY` stays in the caller's environment, never on argv; the script
never reads or echoes credentials. After the push it asserts both platforms
are in the index via `docker buildx imagetools inspect` and does an anonymous
pull check. `PLATFORMS` defaults to `linux/amd64,linux/arm64`.

Honest state of earlier tags: images published before this script were
**unsigned and amd64-only** (even those marked `multi` in `PUBLISHED_IMAGES`).
There is nothing to re-sign retroactively; rollback is to re-tag the old
amd64 digest, which is the previous published image. Tim owns the real ghcr
publish of this CE base image; this script is not used to publish to ghcr
from a lane.

<!-- internal: private dev flow only (Harbor side); the CE copy of this section is rewritten by the scrub rules to the public registry. -->
## Nightly rebuild (Layer 4)

the nightly base-image rebuild job rebuilds each of these and republishes it under the same version tag to the CE release registry (`ghcr.io/modtim`, via `open-core/build_node_images.sh --base-images`; see `PUBLISHED_IMAGES`). CE has no Harbor and no `base_image_bumped` webhook - downstream tenant images rebuild on their own schedule.
