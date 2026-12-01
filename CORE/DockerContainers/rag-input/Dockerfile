FROM python:3.11-slim
RUN mkdir -p /data/input /data/output
# requests + mod_node_auth: resolve the picked LoRA name -> its ref via the
# per-tenant Named Artifact registry (worker-mediated credentials).
RUN pip install --no-cache-dir requests==2.31.0
COPY mod_node_auth.py /app/mod_node_auth.py
COPY entrypoint.py /app/entrypoint.py
WORKDIR /data
ENTRYPOINT ["python3", "/app/entrypoint.py"]
