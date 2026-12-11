"""Auto-Ontology MCP gateway for one LiveSQLBench task.

Runs as the `ao-mcp` sidecar of a task. It serves Auto-Ontology's own curated
read tools, built from Auto-Ontology's own `auto_ontology_mcp.tools` (same
names, descriptions and parameter schemas), with two differences from
Auto-Ontology's MCP server:

* Only the seven context tools exist. `ask_question` (Auto-Ontology's own
  text-to-SQL agent) and `check_readiness` are never registered, so they cannot
  be called, not merely hidden from the client.
* There is no sign-in. The gateway calls its one Auto-Ontology instance with an
  API token that only the gateway holds; the agent container never sees it and
  cannot reach that instance's network.

Settings (environment):
    AUTO_ONTOLOGY_API_URL   the instance's Next.js origin on the ao-<db> network
    AO_API_TOKEN            API token minted for that instance by ao_bench
    AO_GATEWAY_PORT         listen port (default 8000)
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections.abc import Generator

import httpx
from fastmcp import FastMCP

from auto_ontology_mcp import get_version
from auto_ontology_mcp.config import load_settings
from auto_ontology_mcp.server import load_spec
from auto_ontology_mcp.tools import (
    CURATED,
    apply_description,
    names_by_operation_id,
    route_maps,
)

logger = logging.getLogger("ao_gateway")

INSTRUCTIONS = """\
Auto Ontology holds a compiled semantic layer over this task's database: a
glossary of business terms mapped onto real columns, reviewed SQL expressions,
and what each table means. Every tool reads; nothing here changes the database.

1. `search_terms` to find what a business word means here.
2. `get_term`, `get_term_columns`, `get_term_sql_attributes` and
   `get_sql_attribute` to get from a term to its columns and reviewed SQL.
3. `describe_table` for what a table means.
4. `check_answerable` to see how well the layer covers the entities in a question.
"""


class TokenAuth(httpx.Auth):
    """Send the gateway's token, and only it, on every call upstream.

    FastMCP copies incoming request headers onto outbound calls, so any
    credential header from the caller is dropped before ours is set.
    """

    def __init__(self, token: str) -> None:
        self._token = token

    def auth_flow(
        self, request: httpx.Request
    ) -> Generator[httpx.Request, httpx.Response, None]:
        for name in ("authorization", "x-api-key", "cookie"):
            if name in request.headers:
                del request.headers[name]
        request.headers["x-api-key"] = self._token
        yield request


def build() -> FastMCP:
    settings = load_settings()
    token = os.environ.get("AO_API_TOKEN", "").strip()
    if not token:
        raise SystemExit("AO_API_TOKEN is not set")

    spec = load_spec(settings)
    client = httpx.AsyncClient(
        base_url=settings.api_url,
        auth=TokenAuth(token),
        timeout=settings.timeout_s,
    )
    mcp: FastMCP = FastMCP.from_openapi(
        openapi_spec=spec,
        client=client,
        name="auto-ontology",
        route_maps=route_maps(),
        mcp_names=names_by_operation_id(spec),
        mcp_component_fn=apply_description,
        instructions=INSTRUCTIONS,
        version=get_version(),
    )

    # Fail at startup rather than serve a different surface than the one
    # the experiment describes.
    served = sorted(tool.name for tool in asyncio.run(mcp.list_tools()))
    expected = sorted(spec.name for spec in CURATED)
    if served != expected:
        raise SystemExit(f"Gateway would serve {served}, expected {expected}")
    logger.info(
        "Serving %d tools against %s: %s", len(served), settings.api_url, served
    )
    return mcp


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    port = int(os.environ.get("AO_GATEWAY_PORT", "8000"))
    build().run(transport="http", host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
