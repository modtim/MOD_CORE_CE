# --- METADATA BLOCK ---
name = "Texture Set"
description = "Input - Bundle of PBR textures (albedo, normal, roughness, metallic, etc.) auto-classified by filename"
node_kind = "texture_set_input"
category = "Input"
executable_path = "ghcr.io/modtim/texture-set-input:latest"
image_pull_policy = "IfNotPresent"
container_timeout = 300
container_gpu_required = False
input_schema = {"input_type": "image", "input_variables": "NONE"}
output_schema = {"output_type": "texture_set", "file_mode": "batch", "output_variables": "albedo,normal,roughness,metallic,ao,height,emissive"}
configuration_schema = {"extra_variables": {
    "texture_mapping": {
        "type": "string",
        "default": "auto",
        "enum": ["auto", "manual"],
        "enum_labels": {
            "auto": "Auto-detect from filenames",
            "manual": "Manual assignment"
        },
        "description": "How to assign textures to slots. Auto-detect uses filename patterns (albedo, diffuse, basecolor, normal, roughness, etc.)"
    }
}}
metadata = {"accepts_metadata": False, "metadata_required": False}
batch_mode = "batch"
cost_in_credits = 0
tenant_id = None
# --- END METADATA BLOCK ---
