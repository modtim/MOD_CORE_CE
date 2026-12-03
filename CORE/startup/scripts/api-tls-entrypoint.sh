#!/bin/sh
# =============================================================================
# scripts/api-tls-entrypoint.sh — api-tls terminator start (11-30.INTERNAL-
# API-TLS, [V:1.1.3]).
#
# Three jobs, all about ORDER and about ONE stable cert path:
#
# 1. STAGE the leaf into /run/mod-tls/{fullchain.pem,key.pem} (key 0600) from
#    wherever the install keeps it. The compose mounts TWO read-only DIRS —
#    ./internal-tls/api (certs, always in the install dir) and the key dir,
#    which is ./internal-tls/api on a native POSIX mount or the secure
#    state dir on a mount that cannot keep mode 600. DIR binds, not single-
#    file binds: a single-file bind whose host source is missing makes Docker
#    create an empty root-owned DIR at that host path and the generator can
#    then never write the file (the FX.31 trap this repo already documents for
#    the mesh headscale cert). Staging also means the Caddyfile names ONE
#    path in both cases, so the config never has to know where the key lives.
#
# 2. WAIT for that material instead of crash-looping on it: on a fresh install
#    the material legitimately does not exist yet at first start (paid issues
#    it in start-main-server.sh's Step 7c-pre; CE issues it from
#    scripts/first-run-internal-tls.sh). "Not there yet" is normal.
#
# 3. Validate the Caddyfile before running it, so a syntax error is one clear
#    log line instead of Caddy's parse dump (same convention as
#    scripts/caddy-entrypoint.sh).
#
# After the wait times out this exits 1: `restart: unless-stopped` retries, and
# the log names the exact generator command to run. Nothing here can take the
# API down — the API's own hop falls back to http://api:80 whenever the CA
# bundle is unreadable (services/stack_identity.py internal_api_url), so a
# stopped terminator is a stopped OPTIONAL listener, never an outage.
#
# Env:
#   API_TLS_LEAF_DIR        dir holding cert.pem/fullchain.pem (default
#                           /etc/mod-tls/api)
#   API_TLS_KEY_DIRS        dirs to look for key.pem, space-separated, first
#                           hit wins (default "/etc/mod-tls/api /etc/mod-tls-
#                           keys/api")
#   API_TLS_WAIT_SECONDS    how long to wait for the material (default 300)
# =============================================================================

LEAF_DIR="${API_TLS_LEAF_DIR:-/etc/mod-tls/api}"
KEY_DIRS="${API_TLS_KEY_DIRS:-/etc/mod-tls/api /etc/mod-tls-keys/api}"
CADDYFILE="${API_TLS_CADDYFILE:-/etc/caddy/Caddyfile}"
WAIT="${API_TLS_WAIT_SECONDS:-300}"
RUN_DIR="${API_TLS_RUN_DIR:-/run/mod-tls}"

say() { printf 'api-tls: %s\n' "$*"; }

# stage -> 0 when fullchain.pem + a key are present and copied into RUN_DIR.
stage() {
    local d
    [ -f "${LEAF_DIR}/fullchain.pem" ] || return 1
    mkdir -p "${RUN_DIR}" 2>/dev/null || return 1
    chmod 700 "${RUN_DIR}" 2>/dev/null || true
    cp "${LEAF_DIR}/fullchain.pem" "${RUN_DIR}/fullchain.pem" 2>/dev/null || return 1
    for d in ${KEY_DIRS}; do
        if [ -f "${d}/key.pem" ]; then
            cp "${d}/key.pem" "${RUN_DIR}/key.pem" 2>/dev/null || return 1
            chmod 600 "${RUN_DIR}/key.pem" 2>/dev/null || true
            return 0
        fi
    done
    rm -f "${RUN_DIR}/key.pem" 2>/dev/null || true
    return 1
}

elapsed=0
while :; do
    if stage; then
        break
    fi
    if [ "${elapsed}" -ge "${WAIT}" ]; then
        say "ERROR: no internal-TLS leaf after ${WAIT}s (need ${LEAF_DIR}/fullchain.pem + key.pem in: ${KEY_DIRS})."
        say "  This listener serves the install's internal-TLS certificate for the api service."
        say "  Generate it on the HOST, then start this service again:"
        say "    paid:  CORE/startup/lib/internal-certs.sh CORE/startup install"
        say "    CE:    scripts/first-run-internal-tls.sh install"
        say "  The stack->API hop is unaffected: it falls back to http://api:80 while the CA bundle is unreadable."
        exit 1
    fi
    if [ "${elapsed}" -eq 0 ] || [ $((elapsed % 30)) -eq 0 ]; then
        say "waiting for the internal-TLS leaf (${elapsed}s of ${WAIT}s): ${LEAF_DIR}/fullchain.pem + key.pem"
    fi
    sleep 5
    elapsed=$((elapsed + 5))
done

if ! caddy validate --config "${CADDYFILE}" --adapter caddyfile >/dev/null 2>&1; then
    say "ERROR: Caddyfile failed validation: ${CADDYFILE}"
    caddy validate --config "${CADDYFILE}" --adapter caddyfile || true
    exit 1
fi

say "internal-TLS leaf staged at ${RUN_DIR}; starting the api-tls terminator"
exec caddy run --config "${CADDYFILE}" --adapter caddyfile
