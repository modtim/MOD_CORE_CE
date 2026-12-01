# --- METADATA BLOCK ---
name = "RAG Input"
description = "Input — pick a previously-built RAG / knowledge base from your workspace's registry and feed it into a downstream node. A source node (no upload): choose a built KB in RAG_NAME (a dropdown of your registered RAGs) and it emits a wireable RAG handle. Wire its output into a node that accepts a RAG (e.g. Brand VLM Critique, so the critique can retrieve and cite the brand guide). Use this when the KB was built in a separate workflow."
node_kind = "rag_input"
category = "Input"
executable_path = "ghcr.io/modtim/rag-input:latest"
image_pull_policy = "IfNotPresent"
container_timeout = 300
container_gpu_required = False
# SOURCE node — no input ports (it reads a built RAG from the registry, not a
# wired upstream). Emits a single "rag"-typed output port so the canvas only
# lets it connect to a consumer's RAG port (also type "rag").
input_schema = {"input_type": "NONE", "input_variables": "NONE"}
output_schema = {"rag": {"type": "rag", "label": "RAG / KB"}}
configuration_schema = {"extra_variables": {
    "RAG_NAME": {"type": "named_ref", "ref_type": "rag", "default": "", "description": "The built RAG / knowledge base to load. In the WorkflowBuilder this is a dropdown of the KBs your workspace has built (resolved via the Named Artifact registry); free text is also accepted. The node resolves it to the vector-store collection consumers query."}
}}
metadata = {"accepts_metadata": False, "metadata_required": False}
batch_mode = "single"
cost_in_credits = 0
tenant_id = None
node_role = "user"
# --- END METADATA BLOCK ---
