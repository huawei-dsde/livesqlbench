# LiveSQLBench with Codex and Auto-Ontology

Codex solves LiveSQLBench-Large tasks. It reaches the database it is graded on,
OpenAI, and seven read-only tools from an Auto-Ontology semantic layer built
over that database beforehand, and nothing else.

## What the agent gets

| Flag (run_adapter.py) | Effect |
|---|---|
| `--exclude-schema` | Removes `<db>_schema.txt` from `/app/db_assets` and the README. |
| `--exclude-column-meanings` | Removes `<db>_column_meaning_base.json` from `/app/db_assets` and the README. |
| `--exclude-kb` | Removes `<db>_kb.jsonl` from `/app/db_assets` and the README. Not used in this experiment. |
| `--column-comment` | Loads every column meaning into the task database as `COMMENT ON COLUMN`, so `psql \d+` shows them. Independent of `--exclude-column-meanings`. The SQL is mounted only into the database container. |
| `--isolate-agent` | Isolates the agent's network: the task database and OpenAI only (below). For baseline runs. |
| `--auto-ontology` | Adds this database's MCP gateway. Implies `--isolate-agent`. |
| `--databases DB ...` | Generates only the tasks for these databases. |

The tools are Auto-Ontology's own curated read tools, with the same names,
descriptions and schemas, built from `auto_ontology_mcp.tools` at the pinned
commit: `search_terms`, `get_term`, `get_term_columns`,
`get_term_sql_attributes`, `get_sql_attribute`, `describe_table` and
`check_answerable`. `ask_question` (Auto-Ontology's own text-to-SQL agent) and
`check_readiness` are never registered in the gateway, so they cannot be called.

## Isolation

```
outside the task (one per database)          task compose (one per trial)
network ao-<db>                              network task (internal: no route out)
  source-db   benchmark DB + comments          main (codex) ──► postgresql   task DB
  postgres    Auto-Ontology store                   ├─────────► ao-mcp ─────┐ (also on ao-<db>)
  auto-ontology, auto-ontology-frontend             └─────────► egress-proxy ──► *.openai.com, *.chatgpt.com
            ▲                                                               │
            └──────────────── x-api-key, held only by ao-mcp ───────────────┘
```

* `main` is only on `task`, an internal Docker network in isolated gateway mode
  (Docker 28 or later), so it has no route to the host, the internet, any
  Auto-Ontology instance, or another trial. Internal alone is not enough: the
  Docker host keeps an address on such a network, and its ssh port is reachable.
* `ao-mcp` is the only container on `ao-<db>`. It has the instance's API token
  (`env_file`), and `main` does not.
* `egress-proxy` (tinyproxy) forwards HTTPS only, and only to the hosts in
  `ao_bench/egress_proxy/allowlist`.
* In every task, with or without these flags, `main` gets a read-only
  `/etc/codex/config.toml` that turns off Codex's hosted
  web search and the apps and plugins of the signed-in ChatGPT account. They run
  on OpenAI's servers, so the network rules above cannot block them.
* Each database has its own Auto-Ontology project, store volume and network, so
  no two databases share context. Each instance is frozen after it is built:
  compilation is switched off and the ingestion service does not run while it
  serves.

## Auto-Ontology instances

The source database Auto-Ontology ingests is the benchmark's database image
with the column meanings loaded as comments. The same SQL (from
`adapters/livesqlbench/column_comments.py`) is used for `--column-comment`. PII
detection is set off before anything is ingested. Models are in
`ao_bench/models.env`: Nemotron 3.5 Lightning through OpenRouter for chat, and
Nemotron 3.5 Embed 1B through NVIDIA's API catalog for embeddings. The
pinned Auto-Ontology commit calls OpenRouter models through `ChatOpenAI`.
Before it, `ChatNVIDIA` tried NVIDIA's `guided_json` field twice, which
OpenRouter does not enforce, before the standard `response_format`, and it
returned nothing when a reply was cut off at the token limit. About a third of
the structured calls in one compilation produced nothing usable. `models.env`
also raises the token limit, because this model often reasons past
Auto-Ontology's defaults.

From `LiveSQLBench-CLI`, with `OPENROUTER_API_KEY` and `NVIDIA_API_KEY` in the
environment:

```bash
# 1. Benchmark database images (once)
bash adapters/livesqlbench/build_db_images.sh \
  --db-dir data/postgre_table_dumps_large --postgres-base-image postgres:18

# 2. Auto-Ontology, gateway and proxy images, from one pinned commit
uv run python -m ao_bench images --ao-repo ../../auto-ontology --ao-ref david

# 3. Ingest and compile every database, one at a time. Each build ends with a
#    store snapshot and data/ao_instances/<db>/manifest.json (commit, image
#    digests, models, PII setting, term count).
uv run python -m ao_bench build --all
uv run python -m ao_bench status
```

A build fails, and leaves no manifest, gateway token or snapshot, if more than
`--max-model-failures` (default 3) model calls produced nothing usable after
all their retries, whether they raised or returned an unparseable reply. The
manifest records the count either way (`model_call_failures`). `build --all`
carries on past a failed database and lists the ones to rerun with `--force`. Auto-Ontology itself falls back to
deterministic output on such failures and still reports success, so
`ao_bench` checks the ingestion service log, which it keeps as
`data/ao_instances/<db>/compile.log`. The manifest records what compilation
produced (`store_counts`) and the compiler's own summary line.

The benchmark databases have no query history, so compilation produces almost no
SQL attributes: one each in `cybermarket_pattern_large`, `fake_account_large`,
`polar_equipment_large` and `solar_panel_large`, none in the other 14. Elsewhere
`get_sql_attribute` and `get_term_sql_attributes` return nothing.

Compilation is not deterministic. To rerun an experiment on the same semantic
layer, keep `data/ao_instances/` and run `python -m ao_bench restore <db>`
rather than building again.

## Running

Generate one dataset directory per database, so each run touches exactly one
Auto-Ontology instance. The flags apply to the whole experiment. For example,
with the schema and meaning files hidden and comments off:

```bash
EXP=ao-noschema-nomeaning
FLAGS=(--auto-ontology --exclude-schema --exclude-column-meanings)

for db in $(uv run python -m ao_bench status | awk '$2=="built"{print $1}'); do
  uv run python adapters/livesqlbench/run_adapter.py \
    --data-root data/livesqlbench-large-v1 \
    --db-dump-root data/postgre_table_dumps_large \
    --eval-src-dir ../evaluation/src \
    --agent-image livesqlbench-main-codex:latest \
    --output-dir "datasets/$EXP/$db" --databases "$db" --force "${FLAGS[@]}"

  uv run python -m ao_bench up "$db"
  uv run harbor run -p "datasets/$EXP/$db" \
    -a codex -m openai/gpt-6.2-sol \
    --ak reasoning_effort=high --ak use_host_auth=true \
    --job-name "codex-$EXP-$db" -n 3
  uv run python -m ao_bench down "$db"
done
```

### Baseline without Auto-Ontology

Use `--isolate-agent` in place of `--auto-ontology` and keep the other flags the
same. The task then differs only by the missing gateway, MCP entry and
instruction section. No `ao_bench up` or `down` is needed.

```bash
EXP=baseline-noschema-nomeaning
FLAGS=(--isolate-agent --exclude-schema --exclude-column-meanings)
```

## Checks

* `uv run pytest tests/unit/test_livesqlbench_adapter.py` checks which files
  each flag leaves, that comment SQL reaches only the database container, and
  the network layout.
* `ao_bench/isolation_check.sh`, run inside a task's `main`, checks what the
  agent can and cannot reach and which MCP tools are served:
  `docker compose -p <project> -f <task>/environment/docker-compose.yaml exec -T main bash -s < ao_bench/isolation_check.sh`
  (`bash -s -- baseline` for a baseline task).
* The comment SQL was checked against all 18 schemas. Every column was
  commented, and the text matched `aws_context/export_schema.py` exactly.
