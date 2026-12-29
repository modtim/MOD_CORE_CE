# Backup and restore (Community Edition 1.1.5)

> **CE 1.1.5 does not include a backup tool.** There is no backup script
> in the CE extract. This page is a manual procedure taken from the CE
> compose file (`docker-compose.yml`) and the CE first-run scripts. Use
> it as written, then keep the archives off the box. A built-in backup
> tool is planned for CE 1.1.6; until then, this manual procedure is
> the only backup method CE 1.1.5 has.

## Verification status

- **Checked by reading** (not by running): container names, service
  names, volume names and mount paths, host ciphertext paths and
  defaults, Postgres user/database defaults, and the secret files
  (`/var/lib/mod/gocryptfs-pass`, `/var/lib/mod/git-gate-key`) — all
  read from `open-core/overlay/docker-compose.yml`,
  `open-core/overlay/scripts/first-run-secrets.sh`,
  `open-core/overlay/scripts/first-run-sidecar.sh` and
  `open-core/overlay/scripts/first-run-openbao-init.sh`.
- **Run once, 12-28, on a clean test box (CE 1.1.5 candidate, Docker
  29, Compose 5):** the whole backup, then a restore into a fresh
  checkout after `docker compose down -v` and removing `/var/lib/mod`.
  After the restore the login worked, the workflow list, a stored file
  and a stored secret were back, the unseal-key hash matched, a new
  workflow ran, `scripts/ce-doctor.sh` was clean and every service was
  healthy. Two commands as first written failed and are corrected
  below: the checksum step needs `sudo`, and `pg_restore` needs
  `--no-owner`. One run on one box is not a guarantee: confirm a
  restore on a spare box before relying on it.

Run everything from the CE checkout root — that is where
`docker-compose.yml` and `.env` sit. The CE extract has no
`open-core/` directory.

## What to back up

| Piece | Where it lives | How to copy it | Archive |
|---|---|---|---|
| `.env` — every infra secret, including `SECRET_ENCRYPTION_KEY`, `AUDIT_HMAC_KEY`, `POSTGRES_PASSWORD`, `KEYCLOAK_DB_PASSWORD`, the versitygw root keys and `QDRANT_USER_API_KEY` | `<checkout root>/.env`, mode `0600` | plain `cp` | **secrets** |
| App database | volume `postgres_data`, service `postgres-app` (container `my_postgres_db`), mounted at `/var/lib/postgresql/data`; default user `core`, default database `modcore` | `pg_dump -Fc` inside the container | data |
| Keycloak database | volume `keycloak_db_data`, service `keycloak-db` (container `my_keycloak_db`), mounted at `/var/lib/postgresql/data`; user `keycloak`, database `keycloak` | `pg_dump -Fc` inside the container | data |
| Stored files (versitygw) | host dir `${VERSITYGW_CIPHER_PATH:-/var/lib/mod/versitygw-ciphertext}/${CE_TENANT_SLUG:-t1}`, bound into `versitygw` at `/ciphertext-raw` (container `my_versitygw`); the store mounts gocryptfs over `/data` inside the container | `sudo cp -a` the dir | data |
| versitygw IAM store | volume `versitygw-iam`, mounted by `versitygw` at `/iam` | volume tar | data |
| Knowledge Base vectors (Qdrant) | host dir `${QDRANT_CIPHER_PATH:-/var/lib/mod/qdrant-ciphertext}/data`, bound into `qdrant-user` at `/ciphertext-raw` (container `mod_qdrant_user`). **There is no Qdrant named volume** — the old `qdrant-user-data` volume was dropped from the compose file | `sudo cp -a` the dir | data |
| OpenBao secret state | volume `openbao-data`, mounted by `openbao` at `/openbao/data` (single-node `raft` state at `/openbao/data/raft`) | volume tar, with `openbao` stopped | data |
| OpenBao unseal key + init marker | volume `openbao-init-state`, mounted by `openbao-init` at `/state` (key file `unseal_key`, mode `0600`) | volume tar | **secrets** |
| OpenBao break-glass pair | volume `openbao-breakglass`, mounted only into `openbao-init` at `/breakglass` | volume tar | **secrets** |
| OpenBao audit log | volume `openbao-audit`, mounted by `openbao` at `/openbao/logs` (`audit.log`) | volume tar (it only grows — archive it, never delete it) | data |
| gocryptfs passphrase | host file `/var/lib/mod/gocryptfs-pass`, mode `0600`, root-owned — the only key that opens every ciphertext dir above | `sudo cp -a` | **data** — never separate from the ciphertext |
| git-gate shared key | host file `/var/lib/mod/git-gate-key`, mode `0400`, owner `10001:10001` | `sudo cp -a` | **secrets** |
| Worker outbox | volume `mod_worker_outbox`, mounted by `mod-worker` at `/var/lib/mod-worker/outbox` | volume tar | data |
| Worker stack state | volume `mod_worker_stacks`, mounted by `mod-worker` at `/var/lib/mod-worker/stacks` | volume tar | data |
| Registry / stack-ingress (profiles only) | volumes `registry-data`, `registry-auth`, `registry-certs`, `caddy-data`, `caddy-config` | volume tar, only if those profiles were enabled | data |

**Not backed up — they rebuild:** the Valkey cache
(`${VALKEY_CIPHER_PATH:-/var/lib/mod/valkey-ciphertext}/data`, container
`my_redis`), the worker binary volume `mod_worker_bin` (it updates by
image pull), and the node-builder cache `buildkit-state`. A fresh
restore starts those empty.

**Keep the two archives apart.** The **secrets** archive (`.env`,
`openbao-init-state`, `openbao-breakglass`, `git-gate-key`) unlocks
everything else. The **data** archive carries the ciphertext *with*
the gocryptfs passphrase that opens it, so treat it as sensitive too.
Store the two archives in different places, with tighter access than
the data archive. Never print, paste or `cat` the passphrase or any
secret value.

## Back up

Stop the writers first so each copy is consistent. The databases stay
up — `pg_dump` runs against them. Stop every writer of a volume or
host directory you are about to copy:

```bash
docker compose stop api mod-worker mod-dashboard workflow-builder keycloak versitygw openbao redis qdrant-user
# Only if you enabled these profiles (a stopped or absent service is a no-op):
docker compose --profile builder --profile registry --profile stack-ingress \
  stop buildkitd buildkitd-net registry caddy
```

Wait for the stopped encrypted stores to finish (their stop grace
period is 30s) before copying their host directories.

Then take the pieces:

```bash
mkdir -p "<backup-dir>/data" "<backup-dir>/secrets"
cp -p .env "<backup-dir>/secrets/.env"

docker compose exec -T postgres-app \
  sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  > "<backup-dir>/data/app-db.dump"

docker compose exec -T keycloak-db \
  sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  > "<backup-dir>/data/keycloak-db.dump"
```

Each container reads its own `POSTGRES_USER`, `POSTGRES_DB` and
`POSTGRES_PASSWORD` from its own environment, so the same command is
correct for both. Check both dumps are non-empty before continuing.

Volume tars use a bare `alpine` container. No CE service uses the
`alpine` image, so on a machine with internet, pull it once first:
`docker pull alpine`. Without a local copy, the `docker run` steps
try to pull it and fail offline.

```bash
# The compose file sets `name: mod-core-ce`, so volumes are
# `mod-core-ce_<name>` no matter what the install directory is called.
# If you ran compose with -p <name> or set COMPOSE_PROJECT_NAME, use that.
PREFIX=mod-core-ce
for vol in versitygw-iam openbao-data openbao-audit mod_worker_outbox mod_worker_stacks; do
  docker run --rm -v "${PREFIX}_${vol}":/data -v "<backup-dir>/data":/backup alpine \
    tar czf "/backup/${vol}.tar.gz" -C /data .
done
for vol in openbao-init-state openbao-breakglass; do
  docker run --rm -v "${PREFIX}_${vol}":/data -v "<backup-dir>/secrets":/backup alpine \
    tar czf "/backup/${vol}.tar.gz" -C /data .
done
```

Only if you enabled the `registry` or `stack-ingress` profile, archive
its volumes the same way (they exist only with those profiles):

```bash
for vol in registry-data registry-auth registry-certs caddy-data caddy-config; do
  docker run --rm -v "${PREFIX}_${vol}":/data -v "<backup-dir>/data":/backup alpine \
    tar czf "/backup/${vol}.tar.gz" -C /data .
done
```

Confirm the volume names before trusting the tars:

```bash
docker volume ls | grep -E 'openbao|versitygw-iam|mod_worker_outbox|mod_worker_stacks|registry-|caddy-'
```

The host ciphertext directories and key files need `sudo` (the dirs
are `0700` root-owned). Read the paths from `.env` — a bare shell
sees the variables as empty and silently takes the defaults even on
a renamed tenant:

```bash
BASE="$(grep -sE '^VERSITYGW_CIPHER_PATH=' .env | cut -d= -f2-)"
BASE="${BASE:-/var/lib/mod/versitygw-ciphertext}"
SLUG="$(grep -sE '^CE_TENANT_SLUG=' .env | cut -d= -f2-)"
QBASE="$(grep -sE '^QDRANT_CIPHER_PATH=' .env | cut -d= -f2-)"
QBASE="${QBASE:-/var/lib/mod/qdrant-ciphertext}"
mkdir -p "<backup-dir>/data/ciphertext" "<backup-dir>/secrets"
sudo cp -a "$BASE/${SLUG:-t1}" "<backup-dir>/data/ciphertext/versitygw-<tenant>"
sudo cp -a "$QBASE/data" "<backup-dir>/data/ciphertext/qdrant"
sudo cp -a /var/lib/mod/gocryptfs-pass "<backup-dir>/data/ciphertext/gocryptfs-pass"
sudo cp -a /var/lib/mod/git-gate-key "<backup-dir>/secrets/git-gate-key"
```

The `gocryptfs.conf` file each store needs lives **inside** each
ciphertext dir, so `cp -a` carries it along — do not copy files out
of a cipher dir one by one.

Record the unseal-key hash (restore compares against it; the key
itself is never printed) and a checksum list:

```bash
docker run --rm -v "${PREFIX}_openbao-init-state":/data:ro alpine \
  sha256sum /data/unseal_key > "<backup-dir>/secrets/unseal_key.sha256"
(cd "<backup-dir>" && sudo find data secrets -type f -print0 | sort -z | sudo xargs -0 sha256sum > SHA256SUMS)
```

`sudo` is required: the copied ciphertext dirs and key files are
root-owned (`0700`/`0600`), and without it the list silently leaves
out the Qdrant data, the passphrase and `gocryptfs.conf`.

Bring everything you stopped back up:

```bash
docker compose start api mod-worker mod-dashboard workflow-builder keycloak versitygw openbao redis qdrant-user
docker compose --profile builder start buildkitd-net buildkitd
```

Only if you enabled the `registry` or `stack-ingress` profile, also
start those services with the same `--profile` flags you use for
`up` (for example `docker compose --profile registry start registry`).
Do not list `registry` or `caddy` in a `start` when its profile is
not enabled: Compose stops with `registry is missing dependency
registry-init` and exits 1.

**Online variant (no stop).** The two `pg_dump`s are safe on a
running stack — they take a consistent read-only snapshot. Volume
tars and ciphertext copies are not: stop the writers first, as
above.

## Restore onto a new box

1. Install Docker and Docker Compose on the new box.
2. Get the same CE release the old install ran. Record the tag from
   `docker compose ps --format '{{.Image}}'` when you take the backup;
   restore onto the same release first, upgrade afterwards.
3. Copy `.env` into the CE checkout root **before the first boot**.
   `scripts/first-run-secrets.sh` is per-key idempotent: if every
   infra key is already present it generates nothing. Set
   `PUBLIC_HOST` (and `CE_BIND_ADDR` if the old install used it)
   in that same `.env` before the first `docker compose up`.
4. Restore the volumes **before any service that mounts them starts**.
   `docker run -v <name>:/data` creates a missing named volume, so
   the loops both create and fill each one. Backup-side mounts are
   read-only (`:ro`):

   ```bash
   PREFIX=mod-core-ce
   for vol in versitygw-iam openbao-data openbao-audit mod_worker_outbox mod_worker_stacks; do
     docker run --rm -v "${PREFIX}_${vol}":/data -v "<backup-dir>/data":/backup:ro alpine \
       tar xzf "/backup/${vol}.tar.gz" -C /data
   done
   for vol in openbao-init-state openbao-breakglass; do
     docker run --rm -v "${PREFIX}_${vol}":/data -v "<backup-dir>/secrets":/backup:ro alpine \
       tar xzf "/backup/${vol}.tar.gz" -C /data
   done
   for vol in registry-data registry-auth registry-certs caddy-data caddy-config; do
     [ -f "<backup-dir>/data/${vol}.tar.gz" ] || continue
     docker run --rm -v "${PREFIX}_${vol}":/data -v "<backup-dir>/data":/backup:ro alpine \
       tar xzf "/backup/${vol}.tar.gz" -C /data
   done
   ```

   There is **no `qdrant-user-data` tar** — Qdrant restores from
   its host ciphertext dir in step 4b, not from a volume.
4b. Restore the host paths **before the first `docker compose up`**,
   or Docker creates a bind source as an empty directory. Put the
   passphrase file back first, then run
   `scripts/first-run-sidecar.sh`:

   ```bash
   BASE="$(grep -sE '^VERSITYGW_CIPHER_PATH=' .env | cut -d= -f2-)"
   BASE="${BASE:-/var/lib/mod/versitygw-ciphertext}"
   SLUG="$(grep -sE '^CE_TENANT_SLUG=' .env | cut -d= -f2-)"
   QBASE="$(grep -sE '^QDRANT_CIPHER_PATH=' .env | cut -d= -f2-)"
   QBASE="${QBASE:-/var/lib/mod/qdrant-ciphertext}"
   sudo mkdir -p "$BASE" "$QBASE"
   sudo cp -a "<backup-dir>/data/ciphertext/versitygw-<tenant>" "$BASE/${SLUG:-t1}"
   sudo cp -a "<backup-dir>/data/ciphertext/qdrant" "$QBASE/data"
   sudo cp -a "<backup-dir>/data/ciphertext/gocryptfs-pass" /var/lib/mod/gocryptfs-pass
   sudo chown root:root /var/lib/mod/gocryptfs-pass && sudo chmod 0600 /var/lib/mod/gocryptfs-pass
   sudo cp -a "<backup-dir>/secrets/git-gate-key" /var/lib/mod/git-gate-key
   sudo chown 10001:10001 /var/lib/mod/git-gate-key && sudo chmod 0400 /var/lib/mod/git-gate-key
   sudo bash scripts/first-run-sidecar.sh
   ```

   Targets must not already exist (`cp -a` would nest a copy inside
   an existing dir). `first-run-sidecar.sh` refuses to write a new
   key while encrypted data exists, and refuses if the key file is
   missing while ciphertext is present — restore the backed-up
   passphrase first, never generate a new one over old ciphertext.
4c. Create the internal-TLS material for the new checkout, as your
   normal user (not `sudo`), **before the first `docker compose up`**:

   ```bash
   scripts/first-run-internal-tls.sh
   ```

   It is not in the backup (it is per checkout and cheap to remake).
   If you skip it, Docker creates `internal-tls/` as a root-owned
   empty folder when the stack starts, the `api-tls` service waits
   for a certificate that never arrives and stays `unhealthy`. Repair:
   `sudo rm -rf internal-tls`, run the script, then
   `docker compose restart api-tls`.
5. Start the databases only, then restore them. Stage each dump
   inside the container first, then restore it:

   ```bash
   docker compose up -d postgres-app keycloak-db
   docker compose exec -T postgres-app sh -c 'cat > /tmp/restore.dump' \
     < "<backup-dir>/data/app-db.dump"
   docker compose exec postgres-app \
     sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" pg_restore --clean --if-exists --no-owner \
            -U "$POSTGRES_USER" -d "$POSTGRES_DB" /tmp/restore.dump'
   ```

   `--no-owner` matters: the app database holds objects owned by
   short-lived OpenBao database roles (`v-approle-...`) that do not
   exist on the new box. Without the flag `pg_restore` prints 24
   `role ... does not exist` errors and exits 1; with it, it exits 0.

   Repeat both steps against `keycloak-db` with
   `keycloak-db.dump`.
6. `openbao-init-state`, `openbao-breakglass` and `openbao-data`
   must be in place **before** `openbao` starts. Without the
   state volume, `openbao-init` refuses to unseal and fails
   loudly instead of silently re-initialising.
7. `docker compose up -d`, then verify.

## Verify

- [ ] `cd <backup-dir> && sudo sha256sum -c SHA256SUMS` prints `OK` for
      every file, or STOP.
- [ ] Log in on the new box with a tenant that existed on the old
      one, and from another computer at the `PUBLIC_HOST` address.
- [ ] The workflow list is present.
- [ ] A file stored before the move downloads — this proves the
      versitygw ciphertext dir, the passphrase and the versitygw
      credentials all came back.
- [ ] A secret stored before the move still reads back — this
      proves the unseal key and `openbao-data` belong to each
      other.
- [ ] The unseal-key hash matches the one recorded at backup:

  ```bash
  docker run --rm -v "${PREFIX}_openbao-init-state":/data:ro alpine \
    sha256sum /data/unseal_key | cut -d' ' -f1 \
    | diff - <(cut -d' ' -f1 "<backup-dir>/secrets/unseal_key.sha256") \
    && echo "unseal key matches backup"
  ```

- [ ] `scripts/ce-doctor.sh` reports nothing near its memory cap
      and nothing OOM-killed.
- [ ] `docker compose ps` shows every service `healthy`, including
      `openbao` (unsealed).

## Different box, different size

The `CE_*` memory rails in `.env` were chosen for the old box's
RAM. If the new box differs, let the sizing script re-read the
hardware before the first `docker compose up -d`:

```bash
scripts/ce-resize.sh auto
```
