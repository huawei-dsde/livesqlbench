"""AWS Context MCP gateway for one LiveSQLBench task.

Runs as the `aws-mcp` sidecar of a task and forwards MCP calls to AWS Context's
hosted MCP server. Tool descriptions and results are AWS's own, unchanged, with
three differences:

* Only the tools in TOOLS exist. AWS also serves tools that change the graph
  (CreateChangeSet, AcceptCurationProposal, ...); calls to them are refused.
* `agentContextId` and `Region` are removed from the tool schemas and filled in
  here, so the agent can only query this task's database.
* Requests are signed with an AWS key that only the gateway holds.

Settings (environment):
    AGENT_CONTEXT_ID                            the database's Agent Context
    AWS_REGION                                  its region
    AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY    a key limited to that Agent Context
    GATEWAY_PORT                                listen port (default 8000)
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.httpsession import URLLib3Session
from botocore.session import Session

TOOLS = ("context___SearchAgentContext", "context___TraverseAgentContext")
PROTOCOL_VERSION = "2025-06-18"

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr
)
logger = logging.getLogger("aws_context_gateway")

REGION = os.environ["AWS_REGION"]
FIXED = {"agentContextId": os.environ["AGENT_CONTEXT_ID"], "Region": REGION}
URL = f"https://context-mcp.{REGION}.api.aws/mcp"
CREDENTIALS = Session().get_credentials()
HTTP = URLLib3Session(timeout=60, max_pool_connections=10)


def upstream(message: dict[str, Any]) -> dict[str, Any]:
    """Send one JSON-RPC request to AWS and return its reply."""
    body = json.dumps(message)
    for attempt in range(4):
        request = AWSRequest(
            "POST",
            URL,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        SigV4Auth(CREDENTIALS, "context-mcp", REGION).add_auth(request)
        response = HTTP.send(request.prepare())
        if response.status_code != 429 and response.status_code < 500:
            break
        logger.warning("AWS returned %s, attempt %d", response.status_code, attempt + 1)
        time.sleep(2**attempt)
    text = response.text
    for line in text.splitlines():  # a streamed reply ends with the result
        if line.startswith("data:"):
            text = line[5:]
    return json.loads(text)


def load_tools() -> list[dict[str, Any]]:
    """Fetch AWS's definitions of TOOLS, without the fixed arguments."""
    found: dict[str, dict[str, Any]] = {}
    params: dict[str, Any] = {}
    while True:
        reply = upstream({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": params})
        if "result" not in reply:
            raise SystemExit(f"tools/list failed: {reply}")
        found.update({tool["name"]: tool for tool in reply["result"]["tools"]})
        cursor = reply["result"].get("nextCursor")
        if not cursor:
            break
        params = {"cursor": cursor}
    if missing := set(TOOLS) - set(found):
        raise SystemExit(f"AWS Context does not serve {sorted(missing)}")
    tools = [found[name] for name in TOOLS]
    for tool in tools:
        schema = tool["inputSchema"]
        for name in FIXED:
            schema["properties"].pop(name, None)
        schema["required"] = [n for n in schema.get("required", []) if n not in FIXED]
    return tools


def handle(message: dict[str, Any], tools: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Answer one MCP message. Returns None for notifications."""
    if "id" not in message:
        return None
    method, params = message.get("method"), message.get("params") or {}
    reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}

    if method == "initialize":
        result = {
            "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "aws-context", "version": "1.0.0"},
        }
        return {**reply, "result": result}
    if method == "ping":
        return {**reply, "result": {}}
    if method == "tools/list":
        return {**reply, "result": {"tools": tools}}
    if method != "tools/call":
        return {**reply, "error": {"code": -32601, "message": f"Unknown method: {method}"}}

    name = params.get("name")
    if name not in TOOLS:
        return {**reply, "error": {"code": -32602, "message": f"Unknown tool: {name}"}}
    arguments = {**(params.get("arguments") or {}), **FIXED}
    started = time.monotonic()
    answer = upstream(
        {
            "jsonrpc": "2.0",
            "id": message["id"],
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    failed = "error" in answer or answer.get("result", {}).get("isError", False)
    logger.info("%s %s %.1fs", name, "failed" if failed else "ok", time.monotonic() - started)
    return answer


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    tools: list[dict[str, Any]] = []

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        message: Any = None
        try:
            message = json.loads(body)
            reply = handle(message, self.tools)
        except Exception as exc:
            logger.exception("Request failed")
            reply = {
                "jsonrpc": "2.0",
                "id": message.get("id") if isinstance(message, dict) else None,
                "error": {"code": -32603, "message": f"Gateway error: {type(exc).__name__}"},
            }
        self.respond(202 if reply is None else 200, reply)

    def do_GET(self) -> None:  # there is no server-sent stream to open
        self.respond(405, None)

    do_DELETE = do_GET

    def respond(self, status: int, message: dict[str, Any] | None) -> None:
        data = b"" if message is None else json.dumps(message).encode()
        self.send_response(status)
        if data:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: Any) -> None:
        pass


def main() -> None:
    Handler.tools = load_tools()
    # Fail at startup, not mid-task, if the key or the Agent Context is wrong.
    probe = handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": TOOLS[0], "arguments": {"query": "table", "searchType": "AUTO"}},
        },
        Handler.tools,
    )
    if "error" in probe or probe["result"].get("isError"):
        raise SystemExit(f"Test search failed: {json.dumps(probe)[:500]}")
    logger.info("Serving %s for %s", ", ".join(TOOLS), FIXED["agentContextId"])
    port = int(os.environ.get("GATEWAY_PORT", "8000"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
