# MCP gateway sidecar: Auto-Ontology's MCP package, serving only its seven
# context tools against one instance with an API token (see gateway.py).
#
# AO_MCP_IMAGE is Auto-Ontology's own mcp/ image, built by `python -m ao_bench
# images` from the pinned Auto-Ontology commit.
ARG AO_MCP_IMAGE
FROM ${AO_MCP_IMAGE}

COPY gateway.py /app/lsb_gateway.py

ENV AO_GATEWAY_PORT=8000
EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=5s --start-period=10s --retries=12 \
    CMD python -c "import socket; socket.create_connection(('127.0.0.1', 8000), 3).close()"

CMD ["python", "/app/lsb_gateway.py"]
