# MCP gateway sidecar for AWS Context (see gateway.py).
FROM python:3.12-slim

RUN pip install --no-cache-dir botocore

COPY gateway.py /app/gateway.py

EXPOSE 8000

# The port opens only after a test search against AWS has succeeded.
HEALTHCHECK --interval=5s --timeout=5s --start-period=30s --retries=12 \
    CMD python -c "import socket; socket.create_connection(('127.0.0.1', 8000), 3).close()"

CMD ["python", "/app/gateway.py"]
