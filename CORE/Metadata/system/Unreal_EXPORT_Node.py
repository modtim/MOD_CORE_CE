# --- METADATA BLOCK ---
name = "Unreal Export"
description = "Export - Unreal Engine export and integration"
node_kind = "unreal_export"
category = "Export"
executable_path = "ghcr.io/modtim/unreal-export:latest"
input_schema = {"input_type": "any", "file_mode": "multiple", "input_variables": "NONE"}
output_schema = {"output_type": "NONE", "file_mode": "single", "output_variables": "NONE"}
configuration_schema = {"extra_variables": "NONE"}
metadata = {"accepts_metadata": True, "metadata_required": False}
batch_mode = "batch"
cost_in_credits = 1
tenant_id = None
# --- END METADATA BLOCK ---
