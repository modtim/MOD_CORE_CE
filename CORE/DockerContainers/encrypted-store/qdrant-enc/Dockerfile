# CORE/DockerContainers/encrypted-store/qdrant-enc/Dockerfile - CE-QDRANT-ENCRYPT-AT-REST
# (owner Tim Q49 B, 11-30: each store encrypts itself before launch; [V:1.1.3]).
#
# Qdrant (the Knowledge Base / assistant-search user vector store) that encrypts
# ITSELF at rest, on the SAME in-container pattern as valkey-enc / versitygw-enc:
# gocryptfs is mounted INSIDE this container over the store's own data dir
# (/qdrant/storage), so the compose needs NO `:rshared`/`:rslave` propagation and
# NO separate sidecar service. Cross-container mount propagation does not exist on
# Docker Desktop / WSL2 (results-1110/SIDECAR-WSL2-PROBE.md: "path ... is not a
# shared mount"); a FUSE mount inside the container does (same probe: it works).
#
# WHY NOT a Qdrant flag: Qdrant OSS has NO at-rest disk encryption and NO
# snapshot encryption (checked 11-30 in results-1110/BUILD-CE-QDRANT-1130.md;
# CORE/API/tests/test_gy_c6_s1_qdrant_encryption.py pins the same finding). The
# mechanism is gocryptfs over the volume, exactly like the other two stores.
#
# SUPPLY-CHAIN PIN (same discipline as the two Alpine enc images, but this base
# is Debian bookworm, so the packages are pinned by exact Debian VERSION + each
# .deb sha256 is verified BEFORE install; `dpkg -i <local path>` - the CDN is
# never consulted twice). The base is the SAME digest the CE compose already
# pins for qdrant-user (v1.9.4, the server the API's qdrant-client 1.9.2 is
# wire-compat tested against, and the helm chart's pin). Checksums computed in
# this base (2026-12-01) against http://deb.debian.org/debian (bookworm):
#   gocryptfs 2.3-1+b4            sha256 37ac2de5...0cae
#   fuse3 3.14.0-4                sha256 63b97d9b...07ab8
#   libfuse3-3 3.14.0-4           sha256 bf535cec...a918
#   libfuse2 2.9.9-6+b1           sha256 df32b8f6...e2fcd
# Any mismatch FAILS THE BUILD. See README.md for the pin table.
#
# `setpriv` (the capability drop) is already a REAL util-linux binary at
# /usr/bin/setpriv in this Debian base (verified in the base 2026-12-01), so no
# util-linux package is added here - the four packages above are the whole
# closure gocryptfs + fuse3 need on bookworm (gocryptfs pulls libfuse3-3; fuse3
# pulls libfuse3-3; libfuse2 is gocryptfs's own dep). `mountpoint` is coreutils
# (/usr/bin/mountpoint), present in the base.
#
# NO SECRETS: the passphrase is a host-owned 0600 file bind-mounted read-only at
# /run/secrets/gocryptfs-pass at RUN time only - never a build ARG, never ENV,
# never a layer. The store runs as the qdrant image's own uid 0 (the upstream
# image carries no non-root user for qdrant) with CAP_SYS_ADMIN removed from its
# bounding set; only the root gocryptfs daemon holds mount privileges. Port 6333
# is not privileged, so uid 0 is not needed for the listen socket either.

# ---- pinned store base (the digest the CE compose already uses) -------------
ARG QDRANT_BASE=qdrant/qdrant:v1.9.4@sha256:88b78844b09fdea0fece38b897dd684a8c62afe7a2e565f1b08fb42e61e18324
FROM ${QDRANT_BASE}

# Stage-scoped package pins (only this stage installs them). Debian versions,
# not Alpine NEVRA: this base is Debian 12 (bookworm), verified in-base.
# The four VERSIONS below are the ONLY pin inputs: the fetch is
# `apt-get download <pkg>=<version>` (see the RUN), which resolves the Debian
# pool filename itself, so no pool-filename/URL ARGs are needed and no `+`
# ever has to be URL-encoded in a Dockerfile (a RUN is /bin/sh (dash), which
# has no bash `${var//+/%2b}` substitution - the earlier form of this file
# relied on exactly that and failed the build; see the LIVE-BUILD FIX note in
# the RUN below).
ARG GOCRYPTFS_VER=2.3-1+b4
ARG FUSE3_VER=3.14.0-4
ARG LIBFUSE3_VER=3.14.0-4
ARG LIBFUSE2_VER=2.9.9-6+b1
ARG GOCRYPTFS_SHA256=37ac2de51662d435d4e1efc4624d375d96cc5b6273f858a6c4ae0bb5b1370cae
ARG FUSE3_SHA256=63b97d9b9acf9e8346ba59e87aa36a47205f05050808f8e9087dca603fd07ab8
ARG LIBFUSE3_SHA256=bf535cec5e965823fd03199b4029f9e9f3952111eb12824b5d2b96c8cca1a918
ARG LIBFUSE2_SHA256=df32b8f65d819f854e096896890d6ad632b6e520977bb120bb3143b4c66e2fcd

# Fetch each pinned .deb once, verify its sha256, install ONLY from the verified
# local files. `dpkg -i` on the four verified bytes installs exactly what was
# checked (the CDN is never consulted twice); the guard below fails the build if
# a tool is missing.
#
# LIVE-BUILD FIX (PROVE-QDRANT-ENCRYPT-LIVE-113, gpu2, 2026-12-01): the first
# version of this RUN fetched the .debs with `wget` and bash `${VER//+/%2b}`
# URL-encoding. BOTH were wrong IN THIS BASE, and the build failed with
# "exit code 2" (dash's "bad substitution" on `${GOCRYPTFS_VER//+/%2b}` - a
# Dockerfile RUN is /bin/sh, exactly as the comment above already warned):
# the qdrant v1.9.4 Debian base ships NEITHER wget NOR curl (verified in-base
# 2026-12-01: `command -v wget` and `command -v curl` are both MISSING), so there
# was no downloader to call at all. `apt-get download <pkg>=<pinned version>` is
# the fix: it is present in the base, it resolves the exact pool filename for the
# pinned Debian version ITSELF (so no URL-encoding of `+b` is needed anywhere),
# it writes them into the cwd as `<pkg>_<version>_amd64.deb`, and it consults the
# CDN exactly once per package. The sha256 verification and the `dpkg -i` of the
# verified local bytes are UNCHANGED - the pin discipline is identical, only the
# fetch mechanism is corrected. Verified in-base: apt-get download of the four
# pins returns files whose sha256sums match the four ARGs below byte for byte.
RUN set -eu; \
    apt-get -q update >/dev/null; \
    cd /tmp; \
    apt-get -q download gocryptfs=${GOCRYPTFS_VER} fuse3=${FUSE3_VER} libfuse3-3=${LIBFUSE3_VER} libfuse2=${LIBFUSE2_VER}; \
    mv /tmp/gocryptfs_${GOCRYPTFS_VER}_amd64.deb /tmp/g.deb; \
    mv /tmp/fuse3_${FUSE3_VER}_amd64.deb /tmp/f.deb; \
    mv /tmp/libfuse3-3_${LIBFUSE3_VER}_amd64.deb /tmp/lf3.deb; \
    mv /tmp/libfuse2_${LIBFUSE2_VER}_amd64.deb /tmp/lf2.deb; \
    echo "${GOCRYPTFS_SHA256}  /tmp/g.deb" | sha256sum -c -; \
    echo "${FUSE3_SHA256}  /tmp/f.deb" | sha256sum -c -; \
    echo "${LIBFUSE3_SHA256}  /tmp/lf3.deb" | sha256sum -c -; \
    echo "${LIBFUSE2_SHA256}  /tmp/lf2.deb" | sha256sum -c -; \
    dpkg -i /tmp/lf2.deb /tmp/lf3.deb /tmp/f.deb /tmp/g.deb; \
    rm -f /tmp/g.deb /tmp/f.deb /tmp/lf3.deb /tmp/lf2.deb; \
    [ -x /usr/bin/gocryptfs ]; [ -x /usr/bin/fusermount3 ]; \
    [ -x /usr/bin/mountpoint ]; [ -x /usr/bin/setpriv ]

# Fixed in-container paths: /ciphertext-raw = host cipher bind; /qdrant/storage =
# the gocryptfs view (Qdrant's storage dir) created and mounted INSIDE this
# container. The base already ships /qdrant/{qdrant,config,static,entrypoint.sh};
# /qdrant/storage is created by the base at runtime, so mkdir it here too so the
# entrypoint's `[ -d "$DATA_DIR" ]` precondition holds before the first mount.
RUN mkdir -p /ciphertext-raw /qdrant/storage

# The shared entrypoint lives at the CONTEXT ROOT (this Dockerfile is built with
# -f qdrant-enc/Dockerfile from the encrypted-store/ context).
COPY --chmod=755 entrypoint-enc.sh /usr/local/sbin/encstore-entrypoint.sh

# The entrypoint needs mount privileges (SYS_ADMIN + /dev/fuse + apparmor:unconfined
# come from the compose); the store process below drops them. MCW_ENCSTORE=qdrant
# selects the qdrant branch of the shared entrypoint (binary /qdrant/qdrant, uid 0,
# data dir /qdrant/storage).
ENV MCW_ENCSTORE=qdrant

# verify with: docker run --rm --entrypoint /qdrant/qdrant <image> --version
# (the default entrypoint needs the passfile and refuses to start without it); the
# compose's own `command:` args are passed through to the store by the entrypoint.
# The entrypoint cd's into the mounted view and runs qdrant there, so qdrant's
# relative storage_path/snapshots_path resolve INSIDE the encrypted mount.
ENTRYPOINT ["/usr/local/sbin/encstore-entrypoint.sh"]
