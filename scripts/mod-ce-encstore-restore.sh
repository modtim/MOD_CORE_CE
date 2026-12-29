#!/bin/bash
# mod-ce-encstore-restore.sh - put the encrypted-store key copy back into /run/secrets BEFORE Docker restores containers.
#
# WHY THIS IS SEPARATE AND TINY (12-09 reboot outage): the first version of mod-ce-encstore.service ran
# first-run-sidecar.sh from the install checkout. install.sh baked that checkout path into the unit; when the
# install was run from a temporary extract that was later deleted, the unit failed at boot (exit 127) and,
# because docker.service Required it, Docker never started and the whole box stayed down. This script has NO
# dependency on the checkout: install.sh copies it to /usr/local/sbin/mod-ce-encstore-restore and the unit
# calls that fixed path.
#
# Contract: idempotent; never prints the key; ALWAYS exits 0 (a missing key or a restore problem is logged,
# never allowed to block the boot - the stores simply stay down and recover-after-reboot.sh reports it).
#   /var/lib/mod/gocryptfs-pass (persistent, root 0600)  ->  /run/secrets/gocryptfs-pass (0600 file)
# Test hooks (never set in production): MOD_ENCSTORE_PERSIST, MOD_ENCSTORE_RUN_DIR.
set -u
PERSIST="${MOD_ENCSTORE_PERSIST:-/var/lib/mod/gocryptfs-pass}"
RUN_DIR="${MOD_ENCSTORE_RUN_DIR:-/run/secrets}"
TARGET="$RUN_DIR/gocryptfs-pass"
log() { echo "mod-ce-encstore-restore: $*"; }

if ! mkdir -p "$RUN_DIR" 2>/dev/null; then log "cannot create $RUN_DIR (continuing; boot is not blocked)"; exit 0; fi
# the reboot artifact: Docker (or a failed bind) leaves an empty DIRECTORY where the key FILE must be
if [ -d "$TARGET" ] && [ ! -L "$TARGET" ]; then
  if rmdir "$TARGET" 2>/dev/null; then log "removed the empty directory at $TARGET"; else log "$TARGET is a non-empty directory: left alone (boot is not blocked)"; exit 0; fi
fi
if [ ! -f "$PERSIST" ]; then
  log "no persistent key at $PERSIST: nothing to restore (a CE install without encrypted stores, or the key was never created); boot is not blocked"
  exit 0
fi
if install -m 0600 "$PERSIST" "$TARGET" 2>/dev/null; then
  log "restored the key copy to $TARGET (mode 0600; value not printed)"
else
  log "could not copy the key to $TARGET (continuing; boot is not blocked)"
fi
exit 0
