#!/bin/bash
set -e

echo "=== Export Container ===" >&2
echo "Workflow Run: ${WORKFLOW_RUN_ID}" >&2
echo "Tenant: ${TENANT_ID}" >&2

mkdir -p /data/output

python3 /app/export.py

echo "=== Export complete ===" >&2
