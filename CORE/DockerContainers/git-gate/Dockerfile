# git-gate sidecar (C12): the ONLY container in which MOD runs git.
# Holds git + a tiny stdlib HTTP service + a scratch tmpfs. No DB, no vault,
# no MOD secrets, no env of any kind, no network (the compose service runs it
# on an internal-only network; the smoke build uses --network none).
# Python stdlib ThreadingHTTPServer was chosen over a Go binary because this
# image needs git anyway, python:3.11-slim is already a layer other platform
# images share, and a Go binary would add a build stage and a second toolchain
# to sign for a ~350-line service.

FROM python:3.11-slim

# git only: no git-remote-https, no ca-certificates, no curl, no ssh. The
# git-remote-*/git-http-* helpers are deleted in the SAME layer so no network
# helper exists at all (protocol.allow=never in gate.py is the second lock).
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /usr/lib/git-core/git-remote-* /usr/lib/git-core/git-http-*

# non-root: uid/gid 10001, HOME pinned to a nonexistent path
RUN groupadd -g 10001 gategrp \
    && useradd -u 10001 -g 10001 -m -d /nonexistent -s /usr/sbin/nologin gateuser

WORKDIR /app

COPY gate.py /app/gate.py

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# OCI metadata: same keys/values the compose dev-build labels pass
# (open-core/overlay/docker-compose.dev-build.yml); empty defaults are valid.
ARG CE_IMAGE_REVISION=""
ARG CE_IMAGE_TAG="latest"
LABEL org.opencontainers.image.revision="${CE_IMAGE_REVISION}" \
      org.opencontainers.image.version="${CE_IMAGE_TAG}" \
      org.opencontainers.image.source="https://github.com/modtim/MOD_CORE_CE"

EXPOSE 8099

# No HEALTHCHECK here: the compose service owns it (python3 urllib GET /healthz).

USER 10001:10001

CMD ["python3", "/app/gate.py"]
