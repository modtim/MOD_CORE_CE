# --- METADATA BLOCK ---
name = "Nerf Input"
description = "Input - NeRF model input and validation"
node_kind = "nerf_input"
category = "Input"
executable_path = "ghcr.io/modtim/nerf-input:latest"
image_pull_policy = "IfNotPresent"
container_timeout = 300
container_gpu_required = False
input_schema = {"input_type": "NONE", "input_variables": "NONE"}
output_schema = {"output_type": "nerf", "file_mode": "single", "output_variables": "NONE"}
configuration_schema = {"extra_variables": "NONE"}
metadata = {"accepts_metadata": True, "metadata_required": False}
batch_mode = "batch"
cost_in_credits = 0
tenant_id = None
# --- END METADATA BLOCK ---
