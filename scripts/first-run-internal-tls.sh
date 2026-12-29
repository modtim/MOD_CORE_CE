#!/usr/bin/env bash
# =============================================================================
# first-run-internal-tls.sh — CE first-run internal-hop TLS material
# (11-30.INTERNAL-API-TLS, [V:1.1.3]).
#
# Creates, ONCE and idempotently, the files the api-tls sidecar and the stack
# identity injection need:
#
#   internal-tls/ca-bundle.pem   the shared CA bundle (the file the API
#                            bind-mounts at /etc/mod-tls/ca-bundle.pem and
#                            ships to every stack next to its identity token)
#   internal-tls/api/fullchain.pem + cert.pem + ca.pem
#                            the api leaf the api-tls sidecar serves
#   internal-tls/api/key.pem   the leaf key (or, on a mount that cannot keep
#                            mode 600, the same file under the secure state
#                            dir, with internal-tls/KEYS_LOCATION pointing at
#                            it — see scripts/lib/internal-tls-ce.sh)
#
# WHY THIS IS A SEPARATE SCRIPT IN CE: the private tree issues these from
# CORE/startup/lib/internal-certs.sh, which is not part of this edition. This
# script is the CE equivalent for the ONE hop this line covers (stack ->
# manager API), so a default Community Edition install gets the material with
# NO operator cert work at all: `scripts/first-run-secrets.sh` calls it, and
# `scripts/recover-after-reboot.sh` re-runs the renew path at boot.
#
# ORDERING MATTERS: `docker compose up -d` starts the api-tls sidecar, which
# refuses to boot without /etc/mod-tls/api/{fullchain.pem,key.pem}. So the
# generator runs BEFORE compose is ever started (install.sh calls
# first-run-secrets.sh first; first-run-secrets.sh calls this). If it fails,
# this script exits non-zero and the CALLER decides: first-run-secrets.sh
# WARNs and continues, and the sidecar's own `depends_on: api` healthy gate
# plus the inert-by-default setting (stacks.identity_api_tls off, and
# services/stack_identity.py falls back to http://api:80 whenever the CA
# bundle is unreadable) mean a half-installed TLS hop can never take the API
# down — it only leaves the sidecar stopped.
#
# Nothing is printed but file names and counts. No key material, no secret.
#
# Usage: scripts/first-run-internal-tls.sh [install|renew] [--dry]
#   --dry  report what would be issued; write nothing.
# Exit: 0 material present/created, 1 could not create it, 2 bad usage.
# =============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OVERLAY_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
LIB="${SCRIPT_DIR}/lib/internal-tls-ce.sh"

# The overlay dir must be the one holding docker-compose.yml: a wrong dir here
# would mint a CA nobody mounts (same guard first-run-secrets.sh:148 uses).
[ -f "${OVERLAY_DIR}/docker-compose.yml" ] || {
  echo "first-run-internal-tls: ERROR: ${OVERLAY_DIR} has no docker-compose.yml — this script must live in <overlay>/scripts." >&2
  exit 2
}

action="install"
dry="false"
for a in "$@"; do
  case "${a}" in
    install|renew) action="${a}" ;;
    --dry) dry="true" ;;
    *) echo "usage: scripts/first-run-internal-tls.sh [install|renew] [--dry]" >&2; exit 2 ;;
  esac
done

command -v openssl >/dev/null 2>&1 || {
  echo "first-run-internal-tls: WARN: openssl is not on PATH — the internal-TLS material cannot be created. Install openssl (e.g. 'apt-get install openssl' or 'apk add openssl') and re-run scripts/first-run-secrets.sh." >&2
  exit 1
}
[ -f "${LIB}" ] || {
  echo "first-run-internal-tls: WARN: scripts/lib/internal-tls-ce.sh is missing — copy the whole scripts/ tree." >&2
  exit 1
}

# shellcheck source=lib/internal-tls-ce.sh
. "${LIB}"

# REPAIR BEFORE ISSUANCE: the compose mounts the bundle as a single-file bind
# (./internal-tls/ca-bundle.pem -> /etc/mod-tls/ca-bundle.pem). If a previous
# run left the material missing, `docker compose up` created an empty DIRECTORY
# at that host path (the FX.31 trap this repo already documents for the mesh
# headscale cert), and the generator could then never write the file. An EMPTY
# dir at a material path is provably not material, so it is removed with rmdir
# ONLY — a dir with any entry is left exactly as it is and reported.
_itls_repair_empty_dir() {
    local dir="$1" f
    # Only the SINGLE-FILE bind sources are candidates: ./internal-tls/ca-bundle
    # .pem and ./internal-tls/api/key.pem. (./internal-tls/api itself is a DIR
    # mount in the compose, so an empty dir there is normal.)
    for f in ca-bundle.pem api/key.pem; do
        if [ -d "${dir}/${f}" ] && [ ! -e "${dir}/${f}/.keep" ] && [ -z "$(ls -A "${dir}/${f}" 2>/dev/null)" ]; then
            rmdir "${dir}/${f}" 2>/dev/null && echo "first-run-internal-tls: removed the empty directory ${dir}/${f} (a Docker-created bind placeholder, not material)" >&2
        fi
    done
}
_itls_repair_empty_dir "$(_itls_dir "${OVERLAY_DIR}")"

if [ "${dry}" = "true" ]; then
  mod_internal_certs_install_ce "${OVERLAY_DIR}" true
  exit $?
fi

mod_internal_certs_install_ce "${OVERLAY_DIR}" false || {
  echo "first-run-internal-tls: WARN: the internal-TLS material is NOT ready — re-run: scripts/first-run-internal-tls.sh install" >&2
  exit 1
}

# Prove the three things the compose mounts actually exist, so a partial write
# is reported instead of surfacing later as a sidecar crash loop.
dir="${OVERLAY_DIR}/internal-tls"
missing=""
for f in ca-bundle.pem api/cert.pem api/fullchain.pem; do
  [ -s "${dir}/${f}" ] || missing="${missing} ${f}"
done
key="$(_itls_key_path "${dir}" "api/key.pem")"
[ -s "${key}" ] || missing="${missing} api/key.pem"
if [ -n "${missing}" ]; then
  echo "first-run-internal-tls: WARN: still missing after install:${missing}" >&2
  exit 1
fi
echo "first-run-internal-tls: internal-TLS material ready (CA bundle + api leaf; key at ${key})."
exit 0
