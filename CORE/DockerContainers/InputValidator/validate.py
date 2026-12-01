"""
Input Validator Container — validates and ingests files for workflow processing.

Handles ALL input node types (image, mesh, audio, video, nerf, comic_image,
texture_set, text, resource, script) via environment variable configuration.

Ported from input_validator.py. Runs as a Docker container on the Go worker.

Input: Environment variables
Output: /data/output/validation_result.json with validated file references
"""

import json
import os
import sys
from datetime import datetime


API_URL = os.environ.get("API_URL", "http://api:80")
API_KEY = os.environ.get("API_KEY", "")
WORKFLOW_RUN_ID = int(os.environ.get("WORKFLOW_RUN_ID", "0"))
TENANT_ID = int(os.environ.get("TENANT_ID", "0"))
COG_IDS = json.loads(os.environ.get("COG_IDS", "[]"))
INPUT_TYPE = os.environ.get("INPUT_TYPE", "image")
SUPPORTED_EXTENSIONS = json.loads(os.environ.get("SUPPORTED_EXTENSIONS", "[]"))
MIME_TYPE_PREFIX = os.environ.get("MIME_TYPE_PREFIX", "")
MIN_SIZE_BYTES = int(os.environ.get("MIN_SIZE_BYTES", "100"))
VALIDATION_MODE = os.environ.get("VALIDATION_MODE", "validate_exists")
NODE_KIND = os.environ.get("NODE_KIND", "image_input")
NODE_ID = os.environ.get("NODE_ID", "input-1")
# Inline "Text Content" typed into a Text Input node. Injected as TEXT_CONTENT
# (node_data.extraVariables.text_content, uppercased by the API). Only meaningful
# for text input; empty for every other input type.
TEXT_CONTENT = os.environ.get("TEXT_CONTENT", "")


def get_headers():
    if API_KEY:
        return {"X-API-Key": API_KEY, "Content-Type": "application/json"}
    return {"Content-Type": "application/json"}


def log_api_error(context: str, resp):
    """Log full error details from an API response."""
    print(f"   ERROR [{context}]: HTTP {resp.status_code}")
    try:
        body = resp.text[:500]
        print(f"   Response: {body}")
    except Exception:
        pass


def get_service_headers():
    if API_KEY:
        return {"X-API-Key": API_KEY}
    return {}


def create_text_cog(requests, text):
    """Persist inline text as a .txt cog for TENANT_ID via the platform API and
    return the new cog_id (or None on failure).

    A Text Input node with inline "Text Content" but no uploaded file has no cog
    to validate. Rather than special-case a parallel output path, we turn the
    typed text into a real .txt cog exactly as if the user had uploaded one — the
    downstream node then stages and ingests it through the unchanged content-hash
    path. Uses the service upload-text-file endpoint (folder-less mode)."""
    url = f"{API_URL}/v1/assets/service/workflows/upload-text-file"
    data = {
        "filename": "text_input.txt",
        "content": text,
        "tenant_id": str(TENANT_ID),
        "workflow_run_id": str(WORKFLOW_RUN_ID),
    }
    # Form POST — send only the API key header, NOT the JSON Content-Type from
    # get_headers(), so requests sets application/x-www-form-urlencoded.
    try:
        resp = requests.post(url, data=data, headers=get_service_headers(), timeout=30)
    except Exception as e:
        print(f"   ERROR creating text cog: {type(e).__name__}: {e}")
        return None

    if resp.status_code not in (200, 201):
        log_api_error("create text cog", resp)
        return None

    try:
        return int(resp.json().get("cog_id"))
    except Exception as e:
        print(f"   ERROR parsing text cog response: {e}")
        return None


def main():
    import requests

    started_at = datetime.utcnow()

    print(f"\n{'='*70}")
    print(f"INPUT VALIDATOR - {INPUT_TYPE.upper()}")
    print(f"{'='*70}")
    print(f"Workflow Run: {WORKFLOW_RUN_ID}")
    print(f"Tenant: {TENANT_ID}")
    print(f"Cog IDs: {COG_IDS}")
    print(f"Supported Extensions: {SUPPORTED_EXTENSIONS}")
    print(f"Validation Mode: {VALIDATION_MODE}")
    print()

    is_text = INPUT_TYPE == "text" or NODE_KIND == "text_input"

    if not COG_IDS:
        # A file WINS over inline text: when both are present COG_IDS is non-empty
        # and we never reach here. Only when there is no uploaded file do we look
        # at the inline "Text Content" field.
        if is_text and TEXT_CONTENT.strip():
            print("No cogs provided; creating a text cog from inline Text Content...")
            new_cog_id = create_text_cog(requests, TEXT_CONTENT)
            if new_cog_id is None:
                print("FATAL: Could not create a cog from inline text — exiting with error")
                sys.exit(1)
            COG_IDS.append(new_cog_id)
            print(f"   Created text cog {new_cog_id} from inline content ({len(TEXT_CONTENT)} chars)")
        else:
            # Genuinely empty: neither an uploaded file nor inline text.
            print("ERROR: No cog_ids provided")
            if is_text:
                print("   Text Input node received neither an uploaded file nor inline Text Content")
            sys.exit(1)

    # =========================================================================
    # STEP 1: Fetch cog metadata from API
    # =========================================================================
    print("Step 1: Fetching cog metadata...")

    validated_files = []
    errors = []

    for cog_id in COG_IDS:
        print(f"   Validating cog {cog_id}...")

        # Get cog details including content hash
        resp = requests.get(
            f"{API_URL}/v1/workers/tasks/resolve-cog-hash/{cog_id}",
            headers=get_headers(),
            timeout=10
        )

        if resp.status_code != 200:
            errors.append({"cog_id": cog_id, "error": f"Could not resolve cog: {resp.status_code}"})
            log_api_error(f"resolve cog {cog_id}", resp)
            continue

        cog_data = resp.json()
        content_hash = cog_data.get("content_hash", "")
        file_extension = cog_data.get("file_extension", "")
        size_bytes = cog_data.get("size_bytes", 0)

        if not content_hash:
            errors.append({"cog_id": cog_id, "error": "No content hash found"})
            print(f"   ERROR: No content hash for cog {cog_id}")
            continue

        # =====================================================================
        # STEP 2: Validate file extension
        # =====================================================================
        if SUPPORTED_EXTENSIONS:
            ext_with_dot = f".{file_extension.lower()}" if file_extension else ""
            ext_lower = file_extension.lower() if file_extension else ""

            valid_ext = (
                ext_with_dot in [e.lower() for e in SUPPORTED_EXTENSIONS]
                or ext_lower in [e.lower().lstrip('.') for e in SUPPORTED_EXTENSIONS]
            )

            if not valid_ext:
                errors.append({
                    "cog_id": cog_id,
                    "error": f"Unsupported extension: .{file_extension}",
                    "supported": SUPPORTED_EXTENSIONS
                })
                print(f"   WARNING: Unsupported extension .{file_extension} for cog {cog_id}")
                # Don't fail — still include the file but flag the warning

        # =====================================================================
        # STEP 3: Validate file size
        # =====================================================================
        if size_bytes > 0 and size_bytes < MIN_SIZE_BYTES:
            errors.append({
                "cog_id": cog_id,
                "error": f"File too small: {size_bytes} bytes (min: {MIN_SIZE_BYTES})"
            })
            print(f"   WARNING: File too small ({size_bytes} bytes) for cog {cog_id}")

        # =====================================================================
        # STEP 4: Validate MIME type (basic check from extension)
        # =====================================================================
        if MIME_TYPE_PREFIX and file_extension:
            mime_map = {
                "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp",
                "tiff": "image/tiff", "tif": "image/tiff", "heic": "image/heic",
                "mp4": "video/mp4", "mov": "video/quicktime", "avi": "video/x-msvideo",
                "mkv": "video/x-matroska", "webm": "video/webm",
                "wav": "audio/wav", "mp3": "audio/mpeg", "flac": "audio/flac",
                "aac": "audio/aac", "ogg": "audio/ogg",
                "obj": "model/obj", "fbx": "model/fbx", "glb": "model/gltf-binary",
                "gltf": "model/gltf+json", "stl": "model/stl",
            }
            inferred_mime = mime_map.get(file_extension.lower(), "")
            if inferred_mime and not inferred_mime.startswith(MIME_TYPE_PREFIX):
                print(f"   WARNING: MIME type {inferred_mime} doesn't match prefix {MIME_TYPE_PREFIX}")

        # File is valid — add to validated list
        storage_scheme = os.environ.get("STORAGE_SCHEME", "s3")
        bucket = f"tenant-{TENANT_ID}-files"

        validated_files.append({
            "type": INPUT_TYPE,
            "location": f"{storage_scheme}://{bucket}/{content_hash}",
            "file_path": f"{storage_scheme}://{bucket}/{content_hash}",
            "content_hash": content_hash,
            "file_extension": file_extension,
            "size_bytes": size_bytes,
            "cog_id": cog_id,
            "node_id": NODE_ID,
        })

        print(f"   OK: {content_hash[:16]}... (.{file_extension}, {size_bytes/(1024*1024):.2f} MB)")

    # =========================================================================
    # STEP 5: Update processing metadata
    # =========================================================================
    print(f"\nStep 2: Updating processing metadata...")

    try:
        completed_at = datetime.utcnow()
        duration = (completed_at - started_at).total_seconds()

        metadata_payload = {
            "cog_ids": COG_IDS,
            "workflow_run_id": WORKFLOW_RUN_ID,
            "tenant_id": TENANT_ID,
            "metadata_entry": {
                "node_id": NODE_ID,
                "node_name": f"{INPUT_TYPE} Input",
                "node_kind": NODE_KIND,
                "status": "success" if validated_files else "failure",
                "started_at": started_at.isoformat() + "Z",
                "completed_at": completed_at.isoformat() + "Z",
                "duration_seconds": duration,
                "cost": 0,
                "output_files": [],
                "parameters": {},
            }
        }

        resp = requests.post(
            f"{API_URL}/v1/assets/service/batch-update-processing-history",
            json=metadata_payload,
            headers=get_headers(),
            timeout=30
        )
        if resp.status_code == 200:
            print(f"   Processing metadata updated")
        else:
            print(f"   WARNING: Metadata update failed: HTTP {resp.status_code}")
            print(f"   Response: {resp.text[:500]}")
            print(f"   Payload sent: {json.dumps(metadata_payload, default=str)[:500]}")
    except Exception as e:
        print(f"   WARNING: Metadata update error: {type(e).__name__}: {e}")

    # =========================================================================
    # STEP 6: Write output
    # =========================================================================
    result = {
        "status": "success" if validated_files else "failure",
        "input_type": INPUT_TYPE,
        "validated_files": len(validated_files),
        "errors": len(errors),
        "outputs": validated_files,
        "error_details": errors,
    }

    with open("/data/output/validation_result.json", "w") as f:
        json.dump(result, f, indent=2)

    print(f"\nValidation complete: {len(validated_files)} valid, {len(errors)} errors")

    if not validated_files:
        print("FATAL: No valid files — exiting with error")
        sys.exit(1)


if __name__ == "__main__":
    main()
