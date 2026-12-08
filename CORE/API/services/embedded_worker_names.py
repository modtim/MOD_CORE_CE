"""The ONE list of names the manager-embedded worker runs under.

SaaS names it `mod-worker-embedded`; CE/on-prem names the same on-manager worker
`mod-worker-ce` (open-core/overlay/docker-compose.yml `WORKER_NAME`). This module
has NO imports on purpose: app_routing, mesh_relay and routers/persistent_stacks/
_shared.py (which keeps a standalone-import guarantee) all take the constant from
here instead of each mirroring the pair (review finding F-2).
"""
EMBEDDED_WORKER_NAME = "mod-worker-embedded"
EMBEDDED_WORKER_NAMES = (EMBEDDED_WORKER_NAME, "mod-worker-ce")
