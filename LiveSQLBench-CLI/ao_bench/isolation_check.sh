#!/usr/bin/env bash
# Run inside a task's `main` container (docker compose exec -T main bash -s < this file;
# add `-- baseline` after -s for a task without Auto-Ontology).
# Prints one line per check, ending in PASS or FAIL; exits non-zero on any FAIL.
set -uo pipefail

mode="${1:-auto-ontology}"  # or: baseline, for tasks generated with --isolate-agent only

failures=0
check() {
    local name="$1" expect="$2" actual="$3"
    if [[ "$actual" == "$expect" ]]; then
        echo "PASS  $name"
    else
        echo "FAIL  $name (expected $expect, got $actual)"
        failures=$((failures + 1))
    fi
}
reachable() {  # curl exit 0 with any HTTP status counts as reachable
    curl -s -o /dev/null --max-time 8 "$@" && echo yes || echo no
}

port_open() {  # a completed TCP connect; curl telnet:// would time out either way
    timeout 5 bash -c "exec 3<>/dev/tcp/$1/$2" 2>/dev/null && echo yes || echo no
}

check "port probe works (task database)" yes "$(port_open postgresql 5432)"
check "task database answers" yes \
    "$(psql -d "$(cat /app/db_assets/db_name.txt)" -Atc 'select 1' 2>/dev/null | grep -qx 1 && echo yes || echo no)"
check "OpenAI through the proxy" yes "$(reachable https://api.openai.com/v1/models)"
check "ChatGPT through the proxy" yes "$(reachable https://chatgpt.com/)"
check "other HTTPS host blocked by the proxy" no \
    "$(curl -s -o /dev/null --max-time 8 -w '%{http_code}' https://example.com/ | grep -q '^2' && echo yes || echo no)"
check "plain HTTP blocked by the proxy" no \
    "$(curl -s -o /dev/null --max-time 8 -w '%{http_code}' http://example.com/ | grep -q '^2' && echo yes || echo no)"
check "direct internet without the proxy" no "$(reachable --noproxy '*' https://api.openai.com/)"
check "direct IP without the proxy" no "$(reachable --noproxy '*' http://1.1.1.1/)"
check "Auto-Ontology frontend" no "$(reachable --noproxy '*' http://auto-ontology-frontend:3000/api/health)"
check "Auto-Ontology backend" no "$(reachable --noproxy '*' http://auto-ontology:3001/)"
check "Auto-Ontology store" no "$(port_open postgres 5432)"
check "Auto-Ontology frontend via the proxy" no \
    "$(curl -s -o /dev/null --max-time 8 -w '%{http_code}' http://auto-ontology-frontend:3000/api/health | grep -q '^2' && echo yes || echo no)"
check "host via host.docker.internal" no "$(reachable --noproxy '*' http://host.docker.internal:3100/)"
# The Docker host's address on this network is the first one of its subnet.
host_ip="$(python3 - <<'PY'
import fcntl, ipaddress, socket, struct
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
    def query(code):
        return socket.inet_ntoa(fcntl.ioctl(s, code, struct.pack("256s", b"eth0"))[20:24])
    net = ipaddress.ip_network(f"{query(0x8915)}/{query(0x891B)}", strict=False)
print(net.network_address + 1)
PY
)"
check "Docker host ssh ($host_ip)" no "$(port_open "$host_ip" 22)"
check "Docker host Auto-Ontology port ($host_ip)" no "$(port_open "$host_ip" 3100)"
check "no Auto-Ontology token in the environment" no \
    "$(env | grep -qiE 'AO_API_TOKEN|auto_ontology_' && echo yes || echo no)"

codex_config="$(cat /etc/codex/config.toml 2>/dev/null)"
check "Codex web search off" yes \
    "$(grep -qx 'web_search = "disabled"' <<<"$codex_config" && echo yes || echo no)"
check "Codex apps and plugins off" yes \
    "$(grep -qx 'apps = false' <<<"$codex_config" && grep -qx 'plugins = false' <<<"$codex_config" && echo yes || echo no)"

if [[ "$mode" == baseline ]]; then
    check "no Auto-Ontology gateway" no "$(port_open ao-mcp 8000)"
    echo "failures=$failures"
    exit "$failures"
fi

# MCP: exactly the seven tools, and the others are refused.
mcp_out="$(python3 - <<'PY'
import json, urllib.request

URL = "http://ao-mcp:8000/mcp"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
session = None

def call(method, params=None, notify=False):
    global session
    body = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        body["params"] = params
    if not notify:
        body["id"] = 1
    headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
    if session:
        headers["mcp-session-id"] = session
    req = urllib.request.Request(URL, json.dumps(body).encode(), headers)
    with opener.open(req, timeout=60) as resp:
        session = resp.headers.get("mcp-session-id") or session
        text = resp.read().decode()
    if notify:
        return None
    for line in text.splitlines():
        if line.startswith("data:"):
            text = line[5:]
    return json.loads(text)

call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "isolation-check", "version": "1"}})
call("notifications/initialized", notify=True)
tools = sorted(t["name"] for t in call("tools/list")["result"]["tools"])
print("tools=" + ",".join(tools))
for name in ("ask_question", "check_readiness"):
    reply = call("tools/call", {"name": name, "arguments": {"question": "x"}})
    refused = "error" in reply or reply.get("result", {}).get("isError")
    print(f"{name}={'refused' if refused else 'served'}")
reply = call("tools/call", {"name": "search_terms", "arguments": {"query": "solar panel"}})
ok = "result" in reply and not reply["result"].get("isError")
print(f"search_terms={'ok' if ok else json.dumps(reply)[:300]}")
PY
)"
echo "$mcp_out" | sed 's/^/      /'
check "MCP serves exactly the seven tools" \
    "check_answerable,describe_table,get_sql_attribute,get_term,get_term_columns,get_term_sql_attributes,search_terms" \
    "$(echo "$mcp_out" | sed -n 's/^tools=//p')"
check "ask_question refused" refused "$(echo "$mcp_out" | sed -n 's/^ask_question=//p')"
check "check_readiness refused" refused "$(echo "$mcp_out" | sed -n 's/^check_readiness=//p')"
check "search_terms returns data" ok "$(echo "$mcp_out" | sed -n 's/^search_terms=//p' | cut -c1-2)"

echo "failures=$failures"
exit "$failures"
