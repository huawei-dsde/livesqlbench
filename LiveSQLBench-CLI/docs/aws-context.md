# LiveSQLBench with Codex and AWS Context

Codex solves LiveSQLBench-Large tasks. It reaches the database it is graded on,
OpenAI, and two read-only tools from AWS Context, which serve a graph of that
database's tables, columns and column meanings. It reaches nothing else.

## What the agent gets

| Flag (run_adapter.py) | Effect |
|---|---|
| `--aws-context` | Adds this database's AWS Context gateway. Implies `--isolate-agent`. |
| `--isolate-agent` | Isolates the agent's network: the task database and OpenAI only. For baseline runs. |
| `--exclude-schema` | Removes `<db>_schema.txt` from `/app/db_assets` and the README. |
| `--exclude-column-meanings` | Removes `<db>_column_meaning_base.json` from `/app/db_assets` and the README. |
| `--databases DB ...` | Generates only the tasks for these databases. |

The business knowledge file, `<db>_kb.jsonl`, stays in the task. It is not in AWS
Context.

`--aws-context` also adds a short section to the task's instructions
(`_aws_context_section()` in `adapters/livesqlbench/adapter.py`). It names the two
tools and explains that the graph writes names in lower case and prefixes tables
with `<db>_public_`.

### Tools

AWS's MCP server has 18 tools. The gateway serves two, with AWS's own names and
descriptions:

* `context___SearchAgentContext` finds tables and columns by name or meaning.
* `context___TraverseAgentContext` follows links from a search result, such as a
  table's columns or joins.

Both return entries from the graph, and Codex does all the reasoning. The others
are left out:

| Tools | Why not |
|---|---|
| `AgenticRetrieve`, `AgenticRetrieveStream` | A second AI agent, on a model AWS doesn't name. It can return finished SQL, so the score would mix two models |
| `RetrieveKnowledgeBase` | Searches documents in Amazon Bedrock, where we have none |
| `ExecuteSql` | The agent runs its SQL on the task's Postgres |
| `CreateChangeSet`, `UpdateChangeSet`, `AcceptCurationProposal`, `RejectCurationProposal` | Change the graph, so one task could affect the next |
| `PutTrace` | Would let AWS Context learn from earlier tasks |
| The other seven | Only list or manage graphs and their changes |

## Isolation

```
AWS (one Agent Context per database)         task compose (one per trial)
                                             network task (internal: no route out)
                                               main (codex) ──► postgresql   task DB
  AWS Context MCP server ◄── signed, HTTPS ─────────├─────────► aws-mcp       holds the AWS key
                                                    └─────────► egress-proxy ──► *.openai.com, *.chatgpt.com
```

* The network is the same as for Auto-Ontology, with `aws-mcp` in place of
  `ao-mcp`. [auto-ontology.md](auto-ontology.md#isolation) has the details.
* `aws-mcp` holds the AWS key and fills in the Agent Context ID. `main` sees
  neither, so it can't ask for another database's graph.
* Each database has its own key. It allows only the two tools, on one Agent
  Context, and AWS refuses it on any other.

## Building the graphs

Do this once. Run everything from `LiveSQLBench-CLI`. You need:

* AWS CLI 2.43 or later, `psql`, Docker 28 or later, and Python 3.10 or later
* An AWS account with a default VPC in `us-east-1`, and room for 18 Agent Contexts
  (the limit is 20 per account)
* `data/livesqlbench-large-v1/` and `data/postgre_table_dumps_large/` (see the
  [main README](../README.md))
* A network that allows outgoing connections on port 5432, for the `load` step only

```bash
# 1. Docker images: databases, Codex, network proxy and AWS gateway
bash adapters/livesqlbench/build_db_images.sh \
  --db-dir data/postgre_table_dumps_large --postgres-base-image postgres:18
docker build -t livesqlbench-main-codex:latest \
  -f adapters/livesqlbench/template/environment/Dockerfile.codex \
  adapters/livesqlbench/template
docker build -t lsb-egress-proxy:latest ao_bench/egress_proxy
docker build -t lsb-aws-context-gateway:latest aws_context/gateway

# 2. Graphs, for all 18 databases or only the ones you name
aws login
python3 aws_context/setup.py

# 3. One read-only AWS key per database
aws_context/create_access.sh
```

`setup.py` checks what exists before each step, so rerun it after any failure. An
`aws login` session lasts up to 12 hours. Use `--steps` to run only some steps:

| Step | What it does |
|---|---|
| `cluster` | Creates the Aurora PostgreSQL cluster, its network rules and the IAM roles |
| `load` | Loads schema, column comments and rows into Aurora |
| `catalog` | Runs a Glue crawler, then writes the column descriptions into Glue |
| `context` | Creates the Agent Context and waits for its graph |
| `dictionary` | Uploads every column meaning as a data dictionary |
| `enrich` | Adds the descriptions and foreign keys still missing |
| `verify` | Compares the live graph with `schema.sql` and the column meanings, and writes `data/aws_context/<db>/graph.json` |

The cluster accepts connections from any address on port 5432, protected by a
generated password that is saved in `~/.pgpass`. Set `AWS_REGION`, `AURORA_CLUSTER`
or `AURORA_PASSWORD` to change the defaults.

Creating the cluster from nothing has not been tested. The script's settings match
our cluster, but it has only run where that cluster already existed.

### Why it takes this many steps

AWS Context reads structured data only through the Glue Data Catalog, never from
the database itself. AWS documents that Glue can
[collect a schema from Aurora](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.GlueDataCatalog.html)
with its foreign keys and comments, which S3 and Parquet can't hold. That is why we
chose Aurora.

That collection is a preview feature, and it never ran for our cluster. We used a
Glue crawler instead, which brings only names and types. The later steps add the
rest:

* Glue cuts descriptions at 255 characters, so `dictionary` uploads them in full.
* AWS's dictionary import keeps only part of what it is sent, so `enrich` adds
  what is still missing.

### What we add, and what we leave alone

We add only what Aurora's schema collection should have provided: foreign keys and
full column comments. We don't fix AWS's mistakes, because the benchmark measures
AWS Context, faults included.

* **AWS's extra joins stay.** The dictionary import added 17 joins that aren't
  foreign keys, in 6 databases. Seven point to columns that don't exist, and ten
  name no columns. The real foreign key is there too in every case.
  `joinsNotInSchema` in each `graph.json` lists them.
* **Column descriptions use the source text.** The import had rewritten 123 of the
  17,748, usually shorter. We replaced those, because a database comment would have
  arrived in full.
* **30 descriptions are over AWS's 2,048-character limit.** The rest of each is in a
  linked entry.

Never load solution SQL (`sol_sql`) or the ground-truth file, and leave trace
analysis off.

A rebuild gives the same tables, columns, column descriptions and foreign keys.
The table descriptions and extra links can vary, because AWS's import writes them
with a model.

### Cost

* Building and storing the graphs is
  [free](https://aws.amazon.com/data/context/pricing/). Searches cost about $0.0075
  each after a free trial. Each gateway also makes one test search when it starts.
* Aurora is charged while it runs. Only `load` and `catalog` use it, so stop it once
  the graphs are built.
* Glue crawlers are charged per run. Each database is crawled once.

## Running

Codex uses your ChatGPT login (`~/.codex/auth.json`), not an API key. The run needs
no `aws login`, because the gateways have their own keys.

```bash
EXP=aws-noschema-nomeaning
FLAGS=(--aws-context --exclude-schema --exclude-column-meanings)

for db in $(ls data/aws_context); do
  uv run python adapters/livesqlbench/run_adapter.py \
    --data-root data/livesqlbench-large-v1 \
    --db-dump-root data/postgre_table_dumps_large \
    --eval-src-dir ../evaluation/src \
    --agent-image livesqlbench-main-codex:latest \
    --output-dir "datasets/$EXP/$db" --databases "$db" --force "${FLAGS[@]}"

  uv run harbor run -p "datasets/$EXP/$db" \
    -a codex -m openai/gpt-6.2-sol \
    --ak reasoning_effort=high --ak use_host_auth=true \
    --job-name "codex-$EXP-$db" -n 3
done
```

To try one task first, set `db=solar_panel_large`, run the adapter command, then run
the `harbor` command with `-t livesqlbench-solar-panel-1`, `-n 1` and a different
`--job-name`.

To continue a stopped run, use the same commands with the same settings. Harbor keeps
the finished tasks. On a Mac, put `caffeinate -i` before `uv run harbor` so it
doesn't sleep.

### Baseline without AWS Context

Use `--isolate-agent` in place of `--aws-context` and keep the other flags the same.
It is the same baseline as for Auto-Ontology, so it only needs to run once. The
agent can list tables and columns with `psql` in both runs, so only the difference
shows what AWS Context adds.

```bash
EXP=baseline-noschema-nomeaning
FLAGS=(--isolate-agent --exclude-schema --exclude-column-meanings)
```

## Checks

* `python3 aws_context/setup.py --steps verify` compares every graph with its source
  files. It needs `aws login`.
* `uv run pytest tests/unit/test_livesqlbench_adapter.py` checks which files each
  flag leaves and the network layout.
* `ao_bench/isolation_check.sh`, run inside a task's `main`, checks what the agent
  can reach. Use its `baseline` mode, which skips the Auto-Ontology tools. It
  doesn't check the AWS tools:
  `docker compose -p <project> -f <task>/environment/docker-compose.yaml exec -T main bash -s -- baseline < ao_bench/isolation_check.sh`
* The test log says "Evaluator crashed" for any wrong answer. `evaluator_stdout.txt`
  in the trial's `verifier/` folder shows what really happened.

## Files

| File in `aws_context/` | Purpose |
|---|---|
| `setup.py` | Runs every build step |
| `export_schema.py` | Writes `schema.sql`, `comments.sql` and `dictionary.csv` to `data/aurora/<db>/` |
| `load_schema.sh`, `load_rows.sh` | Load the schema, comments and rows into Aurora |
| `create_access.sh` | Creates each database's AWS key, in `data/aws_context/<db>/gateway.env` |
| `gateway/` | The MCP server that each task talks to |

`data/` is gitignored, so the keys are never committed.
