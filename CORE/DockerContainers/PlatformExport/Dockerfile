FROM python:3.11-slim

RUN pip install --no-cache-dir requests

WORKDIR /app
COPY export.py /app/export.py
COPY process.sh /app/process.sh
RUN chmod +x /app/process.sh

ENTRYPOINT ["/app/process.sh"]
