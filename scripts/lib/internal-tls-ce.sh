#!/usr/bin/env bash
# =============================================================================
# scripts/lib/internal-tls-ce.sh — Community Edition internal-hop TLS material
# (11-30.INTERNAL-API-TLS, [V:1.1.3]).
#
# The private tree issues these files with CORE/startup/lib/internal-certs.sh,
# which is NOT part of this edition. This lib is the CE equivalent for the ONE
# hop this line covers — the stack -> manager API hop — and writes the SAME
# layout the paid tree uses, so an install that later moves to another edition
# finds the material already in place:
#
#   <overlay>/internal-tls/ca/{root.crt,intermediate.crt}   the install-local CA
#   <overlay>/internal-tls/ca-bundle.pem                   root + intermediate
#   <overlay>/internal-tls/api/{cert.pem,fullchain.pem}    the api leaf
#   <overlay>/internal-tls/api/key.pem                     the leaf key, UNLESS
#        the overlay dir sits on a mount that cannot keep mode 600 (WSL
#        /mnt/c 9p/drvfs, FAT), where the key lives instead in
#        ${MOD_SECURE_STATE_DIR:-/var/lib/mod}/internal-tls/api/key.pem
#        (falling back to $HOME/.local/state/mod/internal-tls when that is
#        not writable) and internal-tls/KEYS_LOCATION records the path.
#
# POLICY (identical to the paid lib, so the two never disagree):
#   key      ECDSA P-384 (secp384r1); REUSED across renewals — only the cert
#          is re-signed, so a lost cert never forces a new key.
#   leaf     90-day validity, serverAuth, CA:FALSE.
#   SANs     api, my_fastapi_app, api-tls, localhost + IP 127.0.0.1.
#          `api` is the compose network alias the stack dials by (http://api:80
#          and the node builder's convention); `api-tls` is the TLS terminator
#          name (https://api-tls:443) the api-tls sidecar listens on. ONE cert
#          covers both, so flipping stacks.identity_api_tls needs no new
#          material. `my_fastapi_app` is the API container_name in both composes.
#   renewal  re-issued when <30 days remain, or the SANs drift, or the file is
#          missing, or the leaf no longer chains to the CURRENT CA.
#   CA       a dedicated install-local CA (root + intermediate, EC P-384, 10
#          years). CE has no front Caddy local CA to seed from on a default
#          install (the stack-ingress edge is opt-in and uses ACME/BYO), so the
#          dedicated anchor is the only one; it is persisted so renewal never
#          depends on a container being up.
#
# INERT BY DEFAULT: this lib only writes files. Nothing is reconfigured and
# nothing is restarted. The api-tls sidecar is what consumes them, and the
# stack->API URL only flips when stacks.identity_api_tls is on AND the API
# container can read the CA bundle (services/stack_identity.py internal_api_url
# — it falls back to http://api:80 otherwise, so a half-installed TLS hop can
# never break a deploy).
#
# No secret is printed. The CA/leaf private keys are never echoed, never put
# in .env, never logged.
# =============================================================================

MOD_ITLS_OS="${MOD_INTERNAL_TLS_OPENSSL:-openssl}"

_itls_info() { printf 'internal-tls-ce: %s\n' "$*" >&2; }
_itls_warn() { printf 'internal-tls-ce: WARN: %s\n' "$*" >&2; }

# _itls_overlay_dir <scripts_dir> -> the dir holding docker-compose.yml.
_itls_overlay_dir() { printf '%s\n' "$(cd "${1}/.." 2>/dev/null && pwd)"; }

# _itls_dir <overlay> -> internal-tls root.
_itls_dir() { printf '%s/internal-tls\n' "${1}"; }

# _itls_fs_honours_modes <dir> -> 0 when <dir> keeps POSIX modes. Two probes
# (a 600 temp file sticks after chmod; the fs type is not a known mode-ignoring
# one). Both must agree — a WSL drvfs variant can false-pass one of them.
_itls_fs_honours_modes() {
    local d="$1" t ft
    [ -d "${d}" ] || return 1
    t="$(mktemp "${d}/.mode-probe.XXXXXX" 2>/dev/null)" || return 1
    chmod 600 "${t}" 2>/dev/null
    [ "$(stat -c %a "${t}" 2>/dev/null)" = "600" ] || { rm -f "${t}"; return 1; }
    rm -f "${t}"
    ft="$(stat -f -c %T "${d}" 2>/dev/null)"
    case "${ft}" in
        9p*|drvfs*|msdos*|fat*|vfat*) return 1 ;;
    esac
    return 0
}

# _itls_secure_dir -> a writable native-Linux dir (mode 700) that can hold
# private keys: ${MOD_SECURE_STATE_DIR:-/var/lib/mod}/internal-tls, else
# ${HOME:-/tmp}/.local/state/mod/internal-tls.
_itls_secure_dir() {
    local base d
    _itls_secure_try() {
        local t="$1"
        mkdir -p "${t}" 2>/dev/null || return 1
        chmod 700 "${t}" 2>/dev/null || true
        : > "${t}/.wtest" 2>/dev/null || return 1
        rm -f "${t}/.wtest" 2>/dev/null
        _itls_fs_honours_modes "${t}"
    }
    base="${MOD_SECURE_STATE_DIR:-/var/lib/mod}"
    if _itls_secure_try "${base}/internal-tls"; then
        printf '%s\n' "${base}/internal-tls"
        return 0
    fi
    d="${HOME:-/tmp}/.local/state/mod/internal-tls"
    if _itls_secure_try "${d}"; then
        printf '%s\n' "${d}"
        return 0
    fi
    return 1
}

# _itls_migrate_keys <dir> <root> -> move a private key still sitting in the
# install dir into the secure dir: copy, sha256-verify, then remove the insecure
# copy. Idempotent (a second run finds nothing to move).
_itls_migrate_keys() {
    local dir="$1" root="$2" f sf sum_s sum_t
    f="${dir}/api/key.pem"
    [ -s "${f}" ] || return 0
    mkdir -p "${root}/api" 2>/dev/null && chmod 700 "${root}/api" 2>/dev/null || return 0
    sf="${root}/api/key.pem"
    cp "${f}" "${sf}.new" 2>/dev/null || return 0
    sum_s="$(sha256sum "${f}" | awk '{print $1}')"
    sum_t="$(sha256sum "${sf}.new" | awk '{print $1}')"
    if [ -n "${sum_s}" ] && [ "${sum_s}" = "${sum_t}" ]; then
        mv "${sf}.new" "${sf}" 2>/dev/null || { rm -f "${sf}.new" 2>/dev/null; return 0; }
        chmod 600 "${sf}" 2>/dev/null || true
        rm -f "${f}" 2>/dev/null || true
        _itls_info "moved api/key.pem to the secure state dir (${root})"
    else
        rm -f "${sf}.new" 2>/dev/null || true
        _itls_warn "key migration failed verification — left in ${f}; re-run to retry"
    fi
    return 0
}

# _itls_secure_root <dir> [dry] -> the secure dir holding this install's private
# keys, or "" when the install dir's fs honours modes (keys stay put).
# Resolution order: an existing KEYS_LOCATION pointer (still valid); then live
# detection of the install dir's fs. On a non-POSIX mount it creates the secure
# dir (700), migrates any keys still in the install dir, and (re)writes the
# pointer — idempotent. A stale pointer from a moved install is re-resolved.
# A dry run never creates the dir or writes the pointer.
_itls_secure_root() {
    local dir="$1" dry="${2:-false}" root
    if [ -s "${dir}/KEYS_LOCATION" ]; then
        root="$(head -n1 "${dir}/KEYS_LOCATION" 2>/dev/null | tr -d '[:space:]')"
        if [ -n "${root}" ] && [ -d "${root}" ]; then
            [ "${dry}" = "true" ] || _itls_migrate_keys "${dir}" "${root}"
            printf '%s\n' "${root}"
            return 0
        fi
        [ "${dry}" = "true" ] || rm -f "${dir}/KEYS_LOCATION" 2>/dev/null
    fi
    _itls_fs_honours_modes "${dir}" && return 0
    [ "${dry}" = "true" ] && return 0
    root="$(_itls_secure_dir)" || return 0
    _itls_migrate_keys "${dir}" "${root}"
    printf '%s\n' "${root}" > "${dir}/KEYS_LOCATION"
    printf '%s\n' "${root}"
}

# _itls_key_path <dir> <rel> [dry] -> where private key material named <rel>
# belongs: the install dir when the mount honours modes, the secure dir
# otherwise. Creates the secure subdir (700) on first use.
_itls_key_path() {
    local dir="$1" rel="$2" dry="${3:-false}" root d
    root="$(_itls_secure_root "${dir}" "${dry}")"
    [ -n "${root}" ] || { printf '%s\n' "${dir}/${rel}"; return 0; }
    case "${rel}" in
        */*) d="${root}/${rel%/*}"
             [ -d "${d}" ] || { mkdir -p "${d}" 2>/dev/null && chmod 700 "${d}" 2>/dev/null; } ;;
    esac
    printf '%s\n' "${root}/${rel}"
}

# ---------------------------------------------------------------------------
# CA
# ---------------------------------------------------------------------------

# _itls_ca_make <ca_dir> <int_key> <root_key> -> create the dedicated install-
# local CA ONCE: root + intermediate, EC P-384, 10-year life, CA:TRUE, keys
# mode 600 in the paths the caller named (secure dir when the mount needs it).
_itls_ca_make() {
    local ca_dir="$1" int_key="$2" root_key="$3"
    local cnf="${ca_dir}/.ca.cnf" root_key_local=""
    mkdir -p "${ca_dir}" 2>/dev/null || return 1
    if [ -z "${root_key}" ] || [ "${root_key}" = "${ca_dir}/root.key" ]; then
        root_key="${ca_dir}/root.key"
    fi
    cat > "${cnf}" <<'EOF'
[req]
distinguished_name = dn
prompt             = no
[dn]
CN = MOD Community Edition internal CA
[ext_ca]
basicConstraints       = critical,CA:TRUE
keyUsage               = critical,cRLSign,keyCertSign
EOF
    # root
    "$MOD_ITLS_OS" ecparam -name secp384r1 -genkey -noout -out "${root_key}" 2>/dev/null || { rm -f "${cnf}"; return 1; }
    "$MOD_ITLS_OS" req -new -x509 -key "${root_key}" -out "${ca_dir}/root.crt" \
        -days 3650 -config "${cnf}" -extensions ext_ca 2>/dev/null || { rm -f "${cnf}"; return 1; }
    # intermediate, signed by the root
    "$MOD_ITLS_OS" ecparam -name secp384r1 -genkey -noout -out "${int_key}" 2>/dev/null || { rm -f "${cnf}"; return 1; }
    "$MOD_ITLS_OS" req -new -key "${int_key}" -out "${ca_dir}/.int.csr" -config "${cnf}" 2>/dev/null || { rm -f "${cnf}"; return 1; }
    "$MOD_ITLS_OS" x509 -req -in "${ca_dir}/.int.csr" -CA "${ca_dir}/root.crt" -CAkey "${root_key}" \
        -CAcreateserial -out "${ca_dir}/intermediate.crt" -days 3650 -sha384 \
        -extfile "${cnf}" -extensions ext_ca 2>/dev/null || { rm -f "${cnf}" "${ca_dir}/.int.csr"; return 1; }
    rm -f "${cnf}" "${ca_dir}/.int.csr" "${ca_dir}/.srl" 2>/dev/null || true
    chmod 600 "${root_key}" "${int_key}" 2>/dev/null || true
    chmod 644 "${ca_dir}/root.crt" "${ca_dir}/intermediate.crt" 2>/dev/null || true
    return 0
}

# _itls_ca_bundle <dir> -> internal-tls/ca-bundle.pem = root + intermediate.
# This is the single file MOD_INTERNAL_CA_BUNDLE points at, and the file the
# stack receives next to its identity token (services/stack_identity.py).
_itls_ca_bundle() {
    local dir="$1"
    [ -s "${dir}/ca/root.crt" ] && [ -s "${dir}/ca/intermediate.crt" ] || return 1
    cat "${dir}/ca/root.crt" "${dir}/ca/intermediate.crt" > "${dir}/ca-bundle.pem" 2>/dev/null || return 1
    chmod 644 "${dir}/ca-bundle.pem" 2>/dev/null || true
    return 0
}

# mod_internal_ca_ensure_ce <overlay> [dry] -> make sure the CA exists, then
# (re)write the bundle. Idempotent: an existing root+intermediate+key is kept
# untouched (key persistence: a re-run must never mint a new anchor).
mod_internal_ca_ensure_ce() {
    local overlay="${1:-.}" dry="${2:-false}"
    local dir ca_dir int_key root_key
    dir="$(_itls_dir "${overlay}")"
    ca_dir="${dir}/ca"
    int_key="$(_itls_key_path "${dir}" "ca/intermediate.key" "${dry}")"
    root_key="$(_itls_key_path "${dir}" "ca/root.key" "${dry}")"

    if [ -s "${ca_dir}/root.crt" ] && [ -s "${ca_dir}/intermediate.crt" ] && [ -s "${int_key}" ]; then
        [ "${dry}" = "true" ] && { _itls_info "(dry): local CA already present"; return 0; }
        _itls_ca_bundle "${dir}" || return 1
        _itls_info "local CA already present; bundle refreshed"
        return 0
    fi
    if [ "${dry}" = "true" ]; then
        _itls_info "(dry): no local CA present — would create a dedicated install-local CA"
        return 0
    fi
    mkdir -p "${ca_dir}" 2>/dev/null || { _itls_warn "cannot create ${ca_dir}"; return 1; }
    _itls_ca_make "${ca_dir}" "${int_key}" "${root_key}" || { _itls_warn "could not create the local CA"; return 1; }
    _itls_ca_bundle "${dir}" || return 1
    _itls_info "created a dedicated install-local CA (root + intermediate, EC P-384, 10y)"
    return 0
}

# ---------------------------------------------------------------------------
# The api leaf (the cert the api-tls sidecar serves)
# ---------------------------------------------------------------------------

# SANs the api leaf must carry: see the header policy.
ITLS_API_SAN_COMPOSE="api"
ITLS_API_SAN_CONTAINER="my_fastapi_app"
ITLS_API_SAN_TERMINATOR="api-tls"

# _itls_cert_days_left <cert> <days> -> 0 when the cert still has >= days left.
_itls_cert_days_left() {
    local secs=$(( ${2} * 86400 ))
    "$MOD_ITLS_OS" x509 -in "${1}" -noout -checkend "${secs}" >/dev/null 2>&1
}

# _itls_cert_sans_ok <cert> -> 0 when it carries api, my_fastapi_app, api-tls,
# localhost. An OLD leaf minted before this line (no `api-tls`) fails here and
# is re-issued against the SAME key, so the terminator name appears on the next
# renew tick with no new key material.
_itls_cert_sans_ok() {
    local san
    san="$("$MOD_ITLS_OS" x509 -in "${1}" -noout -ext subjectAltName 2>/dev/null)"
    [ -n "${san}" ] || return 1
    echo "${san}" | grep -qE "DNS:api([,]|$)"    || return 1
    echo "${san}" | grep -q "DNS:${ITLS_API_SAN_CONTAINER}" || return 1
    echo "${san}" | grep -q "DNS:${ITLS_API_SAN_TERMINATOR}" || return 1
    echo "${san}" | grep -q "DNS:localhost"      || return 1
    return 0
}

# _itls_cert_chains_ok <dir> <cert> -> 0 when the leaf still verifies against
# the CURRENT CA. Catches a CA re-seed: the old leaf is still valid by date and
# SANs but its issuer is gone, so it must be re-issued.
_itls_cert_chains_ok() {
    local dir="$1" cert="$2"
    if [ -s "${dir}/ca-bundle.pem" ]; then
        "$MOD_ITLS_OS" verify -CAfile "${dir}/ca-bundle.pem" "${cert}" >/dev/null 2>&1
    else
        "$MOD_ITLS_OS" verify -CAfile "${dir}/ca/intermediate.crt" -untrusted "${dir}/ca/root.crt" "${cert}" >/dev/null 2>&1
    fi
}

# mod_internal_api_cert_ensure_ce <overlay> [dry] -> issue (or renew) the api
# leaf. Idempotent: a healthy cert (SANs current, >=30 days left, still chaining
# to the current CA) is left alone and only its key mode is re-tightened.
mod_internal_api_cert_ensure_ce() {
    local overlay="${1:-.}" dry="${2:-false}"
    local dir svc_dir cert key ca fchain cnf
    dir="$(_itls_dir "${overlay}")"
    svc_dir="${dir}/api"
    cert="${svc_dir}/cert.pem"
    key="$(_itls_key_path "${dir}" "api/key.pem" "${dry}")"
    ca="${svc_dir}/ca.pem"
    fchain="${svc_dir}/fullchain.pem"

    if [ -s "${cert}" ] && _itls_cert_days_left "${cert}" 30 \
        && _itls_cert_sans_ok "${cert}" \
        && _itls_cert_chains_ok "${dir}" "${cert}"; then
        [ "${dry}" = "true" ] && { _itls_info "(dry): api cert up to date"; return 0; }
        chmod 600 "${key}" 2>/dev/null || true
        _itls_info "api cert up to date"
        return 0
    fi
    if [ "${dry}" = "true" ]; then
        _itls_info "(dry): api cert is due for (re)issue"
        return 0
    fi
    mkdir -p "${svc_dir}" 2>/dev/null || { _itls_warn "cannot create ${svc_dir}"; return 1; }

    cnf="${svc_dir}/.san.cnf"
    cat > "${cnf}" <<EOF
[req]
distinguished_name = dn
req_extensions     = v3
prompt             = no
[dn]
CN = api
[v3]
basicConstraints       = CA:FALSE
keyUsage               = critical,digitalSignature,keyEncipherment
extendedKeyUsage       = serverAuth
subjectAltName         = @alt
[alt]
DNS.1 = api
DNS.2 = ${ITLS_API_SAN_CONTAINER}
DNS.3 = localhost
DNS.4 = ${ITLS_API_SAN_TERMINATOR}
IP.1  = 127.0.0.1
EOF
    # Key REUSED across renewals (identity continuity); generated only when
    # absent.
    if [ ! -s "${key}" ]; then
        mkdir -p "$(dirname "${key}")" 2>/dev/null || true
        "$MOD_ITLS_OS" ecparam -name secp384r1 -genkey -noout -out "${key}" 2>/dev/null \
            || { rm -f "${cnf}"; _itls_warn "api key generation failed"; return 1; }
    fi
    if "$MOD_ITLS_OS" req -new -key "${key}" -out "${svc_dir}/.csr" -config "${cnf}" 2>/dev/null \
        && "$MOD_ITLS_OS" x509 -req -in "${svc_dir}/.csr" \
            -CA "${dir}/ca/intermediate.crt" -CAkey "$(_itls_key_path "${dir}" "ca/intermediate.key")" \
            -CAcreateserial -out "${cert}" -days 90 -sha384 \
            -extfile "${cnf}" -extensions v3 2>/dev/null; then
        :
    else
        rm -f "${cnf}" "${svc_dir}/.csr" 2>/dev/null || true
        _itls_warn "api cert signing failed"
        return 1
    fi
    rm -f "${cnf}" "${svc_dir}/.csr" 2>/dev/null || true

    # Distribution files: trust bundle + presentable chain (same shapes as the
    # paid tree, so the api-tls sidecar's fullchain mount works either way).
    cat "${dir}/ca/intermediate.crt" "${dir}/ca/root.crt" > "${ca}" 2>/dev/null || true
    cat "${cert}" "${dir}/ca/intermediate.crt" > "${fchain}" 2>/dev/null || true
    chmod 600 "${key}" 2>/dev/null || true
    chmod 644 "${cert}" "${ca}" "${fchain}" 2>/dev/null || true
    _itls_info "api cert issued/renewed (90d, SANs=api,${ITLS_API_SAN_CONTAINER},${ITLS_API_SAN_TERMINATOR},localhost)"
    return 0
}

# _itls_env_keydir <overlay> <dir> [dry] -> keep MOD_INTERNAL_TLS_KEYS_DIR in
# sync with where the private keys live: the secure dir's path in secure mode,
# removed when the keys stay in the install dir. The CE compose (api-tls sidecar)
# interpolates ${MOD_INTERNAL_TLS_KEYS_DIR:-./internal-tls}/api/key.pem to mount
# the leaf key, so the in-container path is stable either way. Written to .env
# (the CE overlay's only env file, generated by first-run-secrets.sh and kept
# across re-runs). Never creates a file that does not exist.
_itls_env_keydir() {
    local overlay="$1" dir="$2" dry="${3:-false}" root line f tmp name
    [ "${dry}" = "true" ] && return 0
    f="${overlay}/.env"
    root="$(_itls_secure_root "${dir}")"
    # A fresh install has no .env yet when this runs (first-run-secrets.sh
    # creates it later in the same pass, and it PRESERVES an existing file
    # byte-for-byte before appending the keys). When the keys DO need the secure
    # dir, the pointer must exist before the first `docker compose up`, so
    # create the file here (0600, one non-secret path line) instead of dropping
    # the pointer. When no secure dir is needed, never create a file.
    if [ ! -f "${f}" ]; then
        [ -n "${root}" ] || return 0
        : > "${f}" || return 0
        chmod 600 "${f}" 2>/dev/null || true
    fi
    if [ -n "${root}" ]; then
        line="MOD_INTERNAL_TLS_KEYS_DIR=${root}"
    else
        line=""
    fi
    name="${line%%=*}"
    if [ -n "${line}" ]; then
        if grep -q "^${name}=" "${f}" 2>/dev/null; then
            tmp="${f}.__itls_env.$$"
            sed "s|^${name}=.*|${line}|" "${f}" > "${tmp}" && mv "${tmp}" "${f}"
        else
            printf '%s\n' "${line}" >> "${f}"
        fi
    else
        grep -q "^${name}=" "${f}" 2>/dev/null || return 0
        tmp="${f}.__itls_env.$$"
        grep -v "^${name}=" "${f}" > "${tmp}" && mv "${tmp}" "${f}"
    fi
    return 0
}

# mod_internal_certs_install_ce <overlay> [dry] -> ensure the CA, then issue
# the api leaf, then record where the keys live. The CE install path
# (scripts/first-run-internal-tls.sh).
mod_internal_certs_install_ce() {
    local overlay="${1:-.}" dry="${2:-false}"
    local dir
    dir="$(_itls_dir "${overlay}")"
    mkdir -p "${dir}" 2>/dev/null || { _itls_warn "cannot create ${dir}"; return 1; }
    mod_internal_ca_ensure_ce "${overlay}" "${dry}" || return 1
    mod_internal_api_cert_ensure_ce "${overlay}" "${dry}" || return 1
    _itls_env_keydir "${overlay}" "${dir}" "${dry}"
    return 0
}

# mod_internal_certs_renew_ce <overlay> [dry] -> the watchdog path: identical
# to install, but a healthy leaf is never re-issued. Safe to run on every tick.
mod_internal_certs_renew_ce() {
    mod_internal_certs_install_ce "${1:-.}" "${2:-false}"
}

# ---------------------------------------------------------------------------
# CLI (only when executed directly, not when sourced).
#   scripts/lib/internal-tls-ce.sh <overlay_dir> [install|renew] [true|false]
# ---------------------------------------------------------------------------
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    set -uo pipefail
    _itls_overlay="${1:-.}"
    _itls_action="${2:-renew}"
    _itls_dry="${3:-false}"
    case "${_itls_action}" in
        install) mod_internal_certs_install_ce "${_itls_overlay}" "${_itls_dry}" ;;
        renew)   mod_internal_certs_renew_ce   "${_itls_overlay}" "${_itls_dry}" ;;
        *) echo "usage: $0 <overlay_dir> [install|renew] [true|false]" >&2; exit 2 ;;
    esac
fi
