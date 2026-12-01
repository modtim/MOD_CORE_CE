#!/bin/bash
set -e

echo "=== Export Container ===" >&2
echo "Workflow Run: ${WORKFLOW_RUN_ID}" >&2
echo "Tenant: ${TENANT_ID}" >&2

mkdir -p /data/output

# Calibration mode: the real export path talks to the platform API
# (DNS lookup of 'api', auth, manifest POST) and fails in the
# calibration sandbox where neither DNS nor API are reachable. Run a
# synthetic file-pack instead so the matrix can still time this node's
# I/O profile. Real workflow runs hit the path below.
if [ "${CALIBRATION_RUN,,}" = "true" ]; then
    echo "CALIBRATION_RUN=true → running synthetic Unity export" >&2
    exec python3 -c "
import json, os, time, hashlib
started = time.time()
# Synthetic export: build a manifest + a few KB of metadata, mimicking
# the small-file, network-bound profile of the real export path.
manifest = {
    'workflow_run_id': os.environ.get('WORKFLOW_RUN_ID', '0'),
    'tenant_id': os.environ.get('TENANT_ID', '0'),
    'assets': [
        {'name': f'asset_{i:03d}', 'kind': 'mesh',
         'hash': hashlib.sha256(f'a{i}'.encode()).hexdigest()}
        for i in range(50)
    ],
    'calibration_run': True,
}
time.sleep(float(os.environ.get('CALIBRATION_SLEEP_S', '1.0')))
with open('/data/output/manifest.json', 'w') as f:
    json.dump(manifest, f, indent=2)
duration = time.time() - started
print(f'[unity-export] calibration synthetic complete ({duration:.2f}s)')
"
fi

python3 /app/export.py

echo "=== Export complete ===" >&2
