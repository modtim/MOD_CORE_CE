#!/bin/bash
# mod-doctor.sh - boot-time self-check for a MOD host (DUR.5, install-reboot-durability).
#
# Installed by install.sh to /usr/local/sbin/mod-doctor and run by mod-doctor.service AFTER docker.service (and by hand:
# `sudo mod-doctor`, `mod-doctor --check-only`). It looks for the failure classes the 12-09 reboot outage produced, fixes the
# SAFE ones and writes ONE clear line per check (to stdout, which systemd sends to the journal, and to syslog via logger):
#
#   CHECK=docker          docker reachable
#   CHECK=encstore_key    /run/secrets/gocryptfs-pass present (restored from /var/lib/mod/gocryptfs-pass: safe fix)
#   CHECK=store_containers  encrypted-store / sidecar containers Exited 127 (restarted: safe fix)
#   CHECK=secret_dirs     /run/mod-secrets/modstack*g* dirs owned by the same uid as /run/mod-secrets (chowned: safe fix)
#   CHECK=identity_tokens stack identity token files missing / empty (REPORT only: needs POST /v1/stacks/<id>/identity-rotate)
#   CHECK=zombies         defunct-process pile-up (> MOD_DOCTOR_ZOMBIE_MAX, default 5000) (REPORT only)
#   CHECK=disk            docker data filesystem > MOD_DOCTOR_DISK_MAX_PCT (default 90) full (REPORT only)
#
# Each line: `mod-doctor: CHECK=<name> STATUS=<ok|fixed|problem|skipped> <detail>`. Never prints a secret (names, counts, sizes,
# modes, owners only). Idempotent. ALWAYS exits 0: a self-check must never block boot. `--check-only` (or
# MOD_DOCTOR_FIX=0) reports without changing anything.
# Test hooks (never set in production): MOD_DOCTOR_DOCKER, MOD_DOCTOR_CHOWN, MOD_DOCTOR_PS, MOD_DOCTOR_DF, MOD_DOCTOR_PERSIST,
# MOD_DOCTOR_RUN_SECRETS, MOD_DOCTOR_STACK_SECRETS, MOD_DOCTOR_LOGGER.
set -u
FIX=1
[ "${MOD_DOCTOR_FIX:-1}" = "0" ] && FIX=0
for a in "$@"; do case "$a" in --check-only) FIX=0 ;; esac; done

DOCKER="${MOD_DOCTOR_DOCKER:-docker}"
CHOWN="${MOD_DOCTOR_CHOWN:-chown}"
PS="${MOD_DOCTOR_PS:-ps}"
DF="${MOD_DOCTOR_DF:-df}"
LOGGER="${MOD_DOCTOR_LOGGER:-logger}"
PERSIST="${MOD_DOCTOR_PERSIST:-/var/lib/mod/gocryptfs-pass}"
RUN_SECRETS="${MOD_DOCTOR_RUN_SECRETS:-/run/secrets}"
STACK_SECRETS="${MOD_DOCTOR_STACK_SECRETS:-/run/mod-secrets}"
ZOMBIE_MAX="${MOD_DOCTOR_ZOMBIE_MAX:-5000}"
DISK_MAX="${MOD_DOCTOR_DISK_MAX_PCT:-90}"
STORE_RE="${MOD_DOCTOR_STORE_RE:-redis|valkey|versitygw|gocryptfs|sidecar|qdrant-enc}"

problems=0
say() {  # say <check> <status> <detail...>
    local line="mod-doctor: CHECK=$1 STATUS=$2 ${*:3}"
    echo "$line"
    command -v "$LOGGER" >/dev/null 2>&1 && "$LOGGER" -t mod-doctor -- "$line" 2>/dev/null
    [ "$2" = "problem" ] && problems=$((problems + 1))
    return 0
}

# ---- docker ---------------------------------------------------------------------------------------------------------
docker_ok=0
if "$DOCKER" info >/dev/null 2>&1; then
    docker_ok=1; say docker ok "daemon reachable"
else
    say docker problem "the docker daemon is not reachable: container checks skipped (start it: systemctl start docker)"
fi

# ---- encrypted-store key copy ---------------------------------------------------------------------------------------
TARGET="$RUN_SECRETS/gocryptfs-pass"
if [ ! -f "$PERSIST" ]; then
    say encstore_key skipped "no persistent key at $PERSIST (a CE install without encrypted stores)"
elif [ -f "$TARGET" ] && [ -s "$TARGET" ]; then
    say encstore_key ok "key copy present at $TARGET (value not printed)"
elif [ "$FIX" = 1 ]; then
    if [ -d "$TARGET" ] && [ ! -L "$TARGET" ]; then rmdir "$TARGET" 2>/dev/null; fi
    mkdir -p "$RUN_SECRETS" 2>/dev/null
    if install -m 0600 "$PERSIST" "$TARGET" 2>/dev/null; then
        say encstore_key fixed "restored the key copy to $TARGET (mode 0600; value not printed)"
    else
        say encstore_key problem "could not restore the key copy to $TARGET"
    fi
else
    say encstore_key problem "key copy missing at $TARGET (check-only: not restored; run mod-doctor without --check-only)"
fi

# ---- encrypted-store / sidecar containers Exited 127 ------------------------------------------------------------------
if [ "$docker_ok" = 1 ]; then
    stuck="$("$DOCKER" ps -a --filter status=exited --format '{{.Names}}|{{.Status}}' 2>/dev/null | awk -F'|' '$2 ~ /\(127\)/ {print $1}' | grep -E "$STORE_RE" || true)"
    if [ -z "$stuck" ]; then
        say store_containers ok "no store/sidecar container is Exited (127)"
    elif [ "$FIX" = 1 ]; then
        restarted=""; failed=""
        for c in $stuck; do
            if "$DOCKER" start "$c" >/dev/null 2>&1; then restarted="$restarted $c"; else failed="$failed $c"; fi
        done
        if [ -z "$failed" ]; then say store_containers fixed "restarted:${restarted}"; else say store_containers problem "could not restart:${failed}"; fi
    else
        say store_containers problem "Exited (127): $(echo $stuck) (check-only: not restarted)"
    fi
else
    say store_containers skipped "docker not reachable"
fi

# ---- stack secret dirs: docker re-creates bind sources as root after a reboot --------------------------------------------
if [ -d "$STACK_SECRETS" ]; then
    want="$(stat -c '%u:%g' "$STACK_SECRETS" 2>/dev/null)"
    want="${MOD_DOCTOR_EXPECT_OWNER:-$want}"
    wrong=""
    for d in "$STACK_SECRETS"/modstack*g*; do
        [ -d "$d" ] || continue
        own="$(stat -c '%u:%g' "$d" 2>/dev/null)"
        [ "$own" != "$want" ] && wrong="$wrong $d"
    done
    if [ -z "$wrong" ]; then
        say secret_dirs ok "every stack secrets dir is owned by $want"
    elif [ "$FIX" = 1 ]; then
        bad=""
        for d in $wrong; do "$CHOWN" "$want" "$d" 2>/dev/null || bad="$bad $d"; done
        if [ -z "$bad" ]; then say secret_dirs fixed "re-owned to $want:$(for d in $wrong; do printf ' %s' "$(basename "$d")"; done)"; else say secret_dirs problem "could not chown:$(for d in $bad; do printf ' %s' "$(basename "$d")"; done)"; fi
    else
        say secret_dirs problem "owned by another uid than $want:$(for d in $wrong; do printf ' %s' "$(basename "$d")"; done) (check-only)"
    fi
else
    say secret_dirs skipped "no $STACK_SECRETS here"
fi

# ---- identity tokens (report only) -------------------------------------------------------------------------------------
if [ -d "$STACK_SECRETS" ]; then
    missing=""
    for d in "$STACK_SECRETS"/modstack*g*; do
        [ -d "$d/identity" ] || continue          # this stack never had a dir-bind identity
        f="$d/identity/mod_identity_token"
        if [ ! -f "$f" ] || [ ! -s "$f" ]; then
            sid="$(basename "$d" | sed -E 's/^modstack([0-9]+)g.*/\1/')"
            missing="$missing $sid"
        fi
    done
    if [ -z "$missing" ]; then say identity_tokens ok "every stack identity token file is present"
    else say identity_tokens problem "token file missing/empty for stack(s):$missing: run POST /v1/stacks/<id>/identity-rotate (or redeploy the stack)"; fi
else
    say identity_tokens skipped "no $STACK_SECRETS here"
fi

# ---- defunct pile-up (report only) -------------------------------------------------------------------------------------
z="$("$PS" -eo stat= 2>/dev/null | grep -c '^Z')"
z="${z:-0}"
if [ "$z" -gt "$ZOMBIE_MAX" ] 2>/dev/null; then
    top="$("$PS" -eo stat=,ppid= 2>/dev/null | awk '$1 ~ /^Z/ {c[$2]++} END {for (p in c) print c[p], p}' | sort -rn | head -1)"
    say zombies problem "$z defunct processes (> $ZOMBIE_MAX); biggest parent: pid ${top#* } ($(echo "$top" | awk '{print $1}') zombies): a container without init: true"
else
    say zombies ok "$z defunct processes"
fi

# ---- disk (report only) ------------------------------------------------------------------------------------------------
dpath="/var/lib/docker"; [ -d "$dpath" ] || dpath="/"
pct="$("$DF" -P "$dpath" 2>/dev/null | awk 'NR==2 {gsub("%","",$5); print $5}')"
if [ -n "${pct:-}" ] && [ "$pct" -gt "$DISK_MAX" ] 2>/dev/null; then
    say disk problem "$dpath is ${pct}% full (> ${DISK_MAX}%): docker system df; prune unused images/volumes"
else
    say disk ok "${dpath} ${pct:-?}% used"
fi

echo "mod-doctor: DONE problems=$problems fix=$FIX"
exit 0
