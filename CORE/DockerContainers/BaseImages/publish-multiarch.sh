#!/usr/bin/env bash
# Publish a curated MOD base image as a REAL multi-arch OCI index.
#
#   ./publish-multiarch.sh --image python-3.12 --registry ghcr.io/modtim \
#       --namespace modtim --tag-suffix none [--publish]
#
# --image accepts only names in the VARIANTS table of build-and-push.sh.
# DRY-RUN is the DEFAULT: the script prints the exact buildx and cosign
# commands it would run and performs NO side effects at all. Push requires
# --publish, and --publish with no COSIGN_KEY exits 6 with the same wording
# as open-core/publish_base_images.py. The private key/password is never
# put on argv or echoed: the caller holds it in COSIGN_KEY and cosign reads
# the key from its own environment/file.
#
# A real push is ONLY ever allowed against a registry passed on the command
# line. Nothing in this script publishes to ghcr unless the caller names it.
# Env (option, not behavioural flag): PLATFORMS, BUILDER.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# variant-dir → tag, copied from build-and-push.sh VARIANTS (never sourced:
# that file runs its whole build loop on source).
declare -A VARIANTS=(
    [python-3.11]="base-python:3.11"
    [python-3.12]="base-python:3.12"
    [node-20]="base-node:20"
    [node-22]="base-node:22"
    [go-1.22]="base-go:1.22"
    [rust-1.78]="base-rust:1.78"
    [java-21]="base-java:21"
    [cuda-12.4-python3.11]="base-cuda:12.4-python3.11"
    [rocm-6.1-python3.11]="base-rocm:3.11"
    [intel-xpu-2025.0]="base-intel-xpu:2025.0"
    [npu-openvino-2025]="base-npu:openvino-2025"
    [alpine-3.19]="base-alpine:3.19"
    [distroless-python-3.11]="base-distroless-python:3.11"
    [distroless-node-20]="base-distroless-node:20"
)
# Multi-arch rows from build-and-push.sh MULTIARCH (CPU tier only).
declare -A MULTIARCH=(
    [python-3.11]=1 [python-3.12]=1
    [node-20]=1     [node-22]=1
    [go-1.22]=1     [rust-1.78]=1  [java-21]=1
    [alpine-3.19]=1
    [distroless-python-3.11]=1 [distroless-node-20]=1
)

image=""
registry=""
namespace=""
tag_suffix="none"
publish=false
dry_run=false

while [ "$#" -gt 0 ]; do
    case "$1" in
        --image) image="${2:?--image needs a value}"; shift 2 ;;
        --registry) registry="${2:?--registry needs a value}"; shift 2 ;;
        --namespace) namespace="${2:?--namespace needs a value}"; shift 2 ;;
        --tag-suffix) tag_suffix="${2:?--tag-suffix needs a value}"; shift 2 ;;
        --publish) publish=true; shift ;;
        --dry-run) dry_run=true; shift ;;
        *) echo "error: unknown argument: $1" >&2; exit 2 ;;
    esac
done

if [ -z "$image" ] || [ -z "$registry" ] || [ -z "$namespace" ]; then
    echo "error: --image, --registry and --namespace are all required" >&2
    exit 2
fi
if [ -z "${VARIANTS[$image]:-}" ]; then
    echo "error: unknown image '$image' (not in VARIANTS)" >&2
    exit 2
fi
if [ -z "${MULTIARCH[$image]:-}" ]; then
    echo "error: '$image' has no arm64 upstream; use build-and-push.sh" >&2
    exit 2
fi

PLATFORMS="${PLATFORMS:-linux/amd64,linux/arm64}"
BUILDER="${BUILDER:-mod-multiarch}"
base_tag="${VARIANTS[$image]}"
tag="$base_tag"
if [ "$tag_suffix" != "none" ]; then
    tag="${base_tag%:*}-${tag_suffix}:${base_tag##*:}"
fi
ref="${registry}/${namespace}/${tag}"

# Builder-creation block copied verbatim from build-and-push.sh.
ensure_builder() {
    if ! docker buildx inspect "$BUILDER" >/dev/null 2>&1; then
        echo "==> creating buildx builder $BUILDER (docker-container driver)"
        docker buildx create --name "$BUILDER" --driver docker-container >/dev/null
    fi
    docker buildx inspect "$BUILDER" --bootstrap >/dev/null
}

# Plan strings: the same commands are executed in --publish mode.
build_cmd="docker buildx build --builder $BUILDER --pull --platform $PLATFORMS -t $ref --push $image"
check_cmd="docker buildx build --builder $BUILDER --pull --platform linux/amd64 -t ${ref}-amd64-check --load $image"
verify_cmd="docker run --rm --entrypoint sh ${ref}-amd64-check -c 'command -v git && git --version && python3 --version && id -u'"
sign_cmd="COSIGN_KEY is held by the caller; cosign sign --key COSIGN_KEY ${ref}@<index-digest>"
inspect_cmd="docker buildx imagetools inspect $ref"
pull_cmd="docker pull $ref"

printf 'PLAN\n  %s\n  %s\n  %s\n  %s\n  %s\n  %s\n' \
    "$build_cmd" "$check_cmd" "$verify_cmd" "$sign_cmd" "$inspect_cmd" "$pull_cmd"

if $dry_run || ! $publish; then
    echo "[dry-run] nothing pushed, nothing signed, no registry touched. Pass --publish to execute."
    exit 0
fi

# Same refusal wording as open-core/publish_base_images.py.
if [ -z "${COSIGN_KEY:-}" ]; then
    echo "PUBLISH REFUSED: COSIGN_KEY is not set - CE images are key-signed (Q9 = A); nothing was pushed." >&2
    exit 6
fi

ensure_builder
if [ "$image" = "python-3.12" ]; then
    echo "==> pre-push amd64 check (git + Python 3.12 + uid 10001)"
    # Verify must run BEFORE the push. Keep the --load check separate so the
    # multi-arch index is never replaced by a single-platform image.
    if ! docker buildx build --builder "$BUILDER" --pull \
        --platform linux/amd64 -t "${ref}-amd64-check" --load "$image"; then
        echo "error: amd64 check build failed; nothing was pushed" >&2
        exit 1
    fi
    out="$(docker run --rm --entrypoint sh "${ref}-amd64-check" \
        -c 'command -v git && git --version && python3 --version && id -u' 2>&1)" || {
        echo "error: pre-push verification failed; nothing was pushed" >&2
        printf '%s\n' "$out" >&2
        exit 1
    }
    printf '%s\n' "$out"
    if ! printf '%s\n' "$out" | grep -q 'git version'; then
        echo "error: git missing in image; nothing was pushed" >&2; exit 1
    fi
    if ! printf '%s\n' "$out" | grep -Eq 'Python 3\.12\.'; then
        echo "error: Python is not 3.12.x; nothing was pushed" >&2; exit 1
    fi
    if ! printf '%s\n' "$out" | grep -Eq '^10001$'; then
        echo "error: uid is not 10001; nothing was pushed" >&2; exit 1
    fi
fi

echo "==> BUILD+PUSH $ref [$PLATFORMS]"
docker buildx build --builder "$BUILDER" --pull \
    --platform "$PLATFORMS" -t "$ref" --push "$image"

digest="$(docker buildx imagetools inspect "$ref" | awk '/^[[:space:]]*Digest:/ {print $2; exit}')"
if [ -z "$digest" ]; then
    echo "error: could not read index digest after push" >&2
    exit 1
fi
echo "==> index digest: $ref@$digest"

# Sign the INDEX BY DIGEST. COSIGN_KEY stays in the environment: never argv.
# shellcheck disable=SC2086
COSIGN_KEY="$COSIGN_KEY" cosign sign --key "$COSIGN_KEY" "$ref@$digest"

# Assert both platforms are in the pushed index, then anonymous pull check.
inspect="$(docker buildx imagetools inspect "$ref")"
printf '%s\n' "$inspect"
if [ "$PLATFORMS" = "linux/amd64,linux/arm64" ]; then
    for plat in linux/amd64 linux/arm64; do
        if ! printf '%s\n' "$inspect" | grep -q "$plat"; then
            echo "error: missing platform $plat in pushed index" >&2
            exit 1
        fi
    done
fi
echo "==> anonymous pull check"
docker pull "$ref" >/dev/null
echo "DONE: $ref@$digest signed, dual-platform, anonymous pull verified"
