FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir requests==2.31.0
COPY entrypoint.py /app/entrypoint.py
COPY mod_node_auth.py /app/mod_node_auth.py
ENTRYPOINT ["python3", "/app/entrypoint.py"]
