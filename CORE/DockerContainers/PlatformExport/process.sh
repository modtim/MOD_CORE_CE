#!/bin/bash
set -e

echo "=== Return Export Container ==="
echo "Workflow Run: ${WORKFLOW_RUN_ID}"
echo "Tenant: ${TENANT_ID}"

mkdir -p /data/output

python3 /app/export.py

echo "=== Export complete ==="
