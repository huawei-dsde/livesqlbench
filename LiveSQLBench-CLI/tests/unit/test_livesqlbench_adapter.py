"""Adapter flags: which files the agent sees, and how the task environment is wired."""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ADAPTER_DIR = Path(__file__).resolve().parents[2] / "adapters" / "livesqlbench"
sys.path.insert(0, str(ADAPTER_DIR))

from adapter import AO_TOOLS, LiveSQLBenchAdapter  # noqa: E402
from column_comments import build_comment_sql, meaning_to_text  # noqa: E402

DB = "toy_db"
MEANINGS = {
    f"{DB}|Orders|order_id": "Unique order id.",
    f"{DB}|Orders|note": "Free text, e.g. 'rush'.",
    f"{DB}|orders|payload": {
        "column_meaning": "Raw order JSON.",
        "fields_meaning": {"customer": {"tier": "Loyalty tier"}},
    },
}


@pytest.fixture
def layout(tmp_path: Path) -> dict[str, Path]:
    data_root = tmp_path / "data"
    db_dir = data_root / DB
    db_dir.mkdir(parents=True)
    (db_dir / f"{DB}_schema.txt").write_text("CREATE TABLE ...\n")
    (db_dir / f"{DB}_kb.jsonl").write_text("{}\n")
    (db_dir / f"{DB}_column_meaning_base.json").write_text(json.dumps(MEANINGS))
    data_jsonl = data_root / "data.jsonl"
    data_jsonl.write_text(
        json.dumps(
            {
                "instance_id": "toy_1",
                "selected_database": DB,
                "query": "How many orders?",
                "preprocess_sql": ["UPDATE orders SET note = NULL"],
            }
        )
        + "\n"
    )
    eval_src = tmp_path / "eval_src"
    eval_src.mkdir()
    dumps = tmp_path / "dumps"
    dumps.mkdir()
    instances = tmp_path / "ao_instances"
    (instances / DB).mkdir(parents=True)
    (instances / DB / "gateway.env").write_text("AO_API_TOKEN=secret\n")
    contexts = tmp_path / "aws_context"
    (contexts / DB).mkdir(parents=True)
    (contexts / DB / "gateway.env").write_text("AWS_SECRET_ACCESS_KEY=secret\n")
    return {
        "contexts": contexts,
        "data_root": data_root,
        "data_jsonl": data_jsonl,
        "eval_src": eval_src,
        "dumps": dumps,
        "instances": instances,
        "out": tmp_path / "out",
    }


def generate(layout: dict[str, Path], **flags: object) -> Path:
    adapter = LiveSQLBenchAdapter(
        task_dir=layout["out"],
        data_jsonl=layout["data_jsonl"],
        data_root=layout["data_root"],
        eval_src_dir=layout["eval_src"],
        db_dump_root=layout["dumps"],
        agent_image="agent:latest",
        ao_instances_dir=layout["instances"],
        aws_context_dir=layout["contexts"],
        **flags,
    )
    return layout["out"] / adapter.generate_task_by_source_id("toy_1")


def compose_of(task: Path) -> dict:
    return yaml.safe_load((task / "environment" / "docker-compose.yaml").read_text())


def test_default_task_is_unchanged_in_shape(layout: dict[str, Path]) -> None:
    task = generate(layout)
    compose = compose_of(task)

    assert compose["services"]["main"]["image"] == "agent:latest"
    assert compose["services"]["postgresql"]["image"] == f"livesqlbench-db-{DB}:latest"
    assert set(compose["services"]) == {"main", "postgresql"}
    assert "networks" not in compose
    assert not (task / "environment" / "db_init").exists()
    assert (
        "mcp_servers"
        not in tomllib.loads((task / "task.toml").read_text())["environment"]
    )

    assets = {p.name for p in (task / "environment" / "db_assets").iterdir()}
    assert {
        f"{DB}_schema.txt",
        f"{DB}_kb.jsonl",
        f"{DB}_column_meaning_base.json",
    } <= assets
    assert "Semantic layer" not in (task / "instruction.md").read_text()


@pytest.mark.parametrize(
    ("flag", "filename"),
    [
        ("exclude_schema", f"{DB}_schema.txt"),
        ("exclude_column_meanings", f"{DB}_column_meaning_base.json"),
        ("exclude_kb", f"{DB}_kb.jsonl"),
    ],
)
def test_exclude_flags_hide_exactly_one_file(
    layout: dict[str, Path], flag: str, filename: str
) -> None:
    task = generate(layout, **{flag: True})

    assets = {p.name for p in (task / "environment" / "db_assets").iterdir()}
    assert filename not in assets
    assert (
        len(
            {f"{DB}_schema.txt", f"{DB}_kb.jsonl", f"{DB}_column_meaning_base.json"}
            & assets
        )
        == 2
    )
    for doc in (
        task / "instruction.md",
        task / "environment" / "documents" / "README_TASK.md",
    ):
        assert filename not in doc.read_text()


def test_column_comment_reaches_only_the_database(layout: dict[str, Path]) -> None:
    task = generate(layout, column_comment=True, exclude_column_meanings=True)
    services = compose_of(task)["services"]

    init_sql = (task / "environment" / "db_init" / "preprocess.sql").read_text()
    assert "COMMENT ON COLUMN" in init_sql
    assert "Unique order id." in init_sql
    # Comments first, then the task's own preprocess SQL.
    assert init_sql.index("COMMIT;") < init_sql.index("UPDATE orders SET note = NULL")

    postgresql = services["postgresql"]
    assert postgresql["environment"]["PREPROCESS_SQL_FILE"] == (
        "/docker-entrypoint-initdb.d/db_init/preprocess.sql"
    )
    assert "./db_init:/docker-entrypoint-initdb.d/db_init:ro" in postgresql["volumes"]
    assert not any("db_init" in volume for volume in services["main"]["volumes"])

    # Independent of the comments, the meaning file is still hidden from main.
    assets = {p.name for p in (task / "environment" / "db_assets").iterdir()}
    assert f"{DB}_column_meaning_base.json" not in assets
    assert (
        "COMMENT ON"
        not in (task / "environment" / "db_assets" / "preprocess.sql").read_text()
    )


def test_auto_ontology_isolates_main(layout: dict[str, Path]) -> None:
    task = generate(layout, auto_ontology=True)
    compose = compose_of(task)
    services = compose["services"]

    assert compose["networks"]["task"] == {
        "internal": True,
        "driver_opts": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"},
    }
    assert compose["networks"]["ao"] == {"external": True, "name": f"ao-{DB}"}
    assert services["main"]["networks"] == ["task"]
    assert services["postgresql"]["networks"] == ["task"]
    assert services["egress-proxy"]["networks"] == ["task", "egress"]
    # Only the gateway touches the Auto-Ontology network, and only it gets the token.
    assert [
        name for name, svc in services.items() if "ao" in svc.get("networks", [])
    ] == ["ao-mcp"]
    assert services["ao-mcp"]["env_file"] == [
        str(layout["instances"] / DB / "gateway.env")
    ]
    assert "env_file" not in services["main"]
    assert "ao-mcp" in services["main"]["environment"]["NO_PROXY"]
    assert services["main"]["environment"]["HTTPS_PROXY"] == "http://egress-proxy:3128"

    mcp = tomllib.loads((task / "task.toml").read_text())["environment"]["mcp_servers"]
    assert mcp == [
        {
            "name": "auto-ontology",
            "transport": "streamable-http",
            "url": "http://ao-mcp:8000/mcp",
        }
    ]
    instruction = (task / "instruction.md").read_text()
    for tool in AO_TOOLS:
        assert f"`{tool}`" in instruction
    assert "ask_question" not in instruction


@pytest.mark.parametrize("flags", [{}, {"isolate_agent": True}, {"auto_ontology": True}])
def test_web_search_and_apps_are_off_in_every_task(
    layout: dict[str, Path], flags: dict[str, bool]
) -> None:
    task = generate(layout, **flags)

    volumes = compose_of(task)["services"]["main"]["volumes"]
    assert "./codex/config.toml:/etc/codex/config.toml:ro" in volumes
    codex = tomllib.loads((task / "environment" / "codex" / "config.toml").read_text())
    assert codex["web_search"] == "disabled"
    assert not any(codex["features"].values())


def test_baseline_differs_from_auto_ontology_only_by_the_gateway(
    layout: dict[str, Path],
) -> None:
    baseline = generate(layout, isolate_agent=True)
    base = compose_of(baseline)
    assert "mcp_servers" not in tomllib.loads((baseline / "task.toml").read_text())["environment"]
    assert "Semantic layer" not in (baseline / "instruction.md").read_text()

    layout["out"] = layout["out"].with_name("out_ao")
    ao = compose_of(generate(layout, auto_ontology=True))
    del ao["services"]["ao-mcp"], ao["networks"]["ao"]
    del ao["services"]["main"]["depends_on"]["ao-mcp"]
    for key in ("NO_PROXY", "no_proxy"):
        env = ao["services"]["main"]["environment"]
        env[key] = env[key].removesuffix(",ao-mcp")
    assert base == ao


def test_auto_ontology_requires_a_built_instance(layout: dict[str, Path]) -> None:
    (layout["instances"] / DB / "gateway.env").unlink()
    with pytest.raises(FileNotFoundError, match="build the Auto-Ontology instance"):
        generate(layout, auto_ontology=True)


def test_aws_context_adds_only_the_gateway(layout: dict[str, Path]) -> None:
    baseline = generate(layout, isolate_agent=True)
    base = compose_of(baseline)
    assert "AWS" not in (baseline / "instruction.md").read_text()

    layout["out"] = layout["out"].with_name("out_aws")
    task = generate(layout, aws_context=True)
    mcp = tomllib.loads((task / "task.toml").read_text())["environment"]["mcp_servers"]
    assert mcp == [
        {
            "name": "aws-context",
            "transport": "streamable-http",
            "url": "http://aws-mcp:8000/mcp",
        }
    ]
    assert f"`{DB}_public_<table>`" in (task / "instruction.md").read_text()

    aws = compose_of(task)
    # Only the gateway gets the AWS key.
    assert [name for name, svc in aws["services"].items() if "env_file" in svc] == ["aws-mcp"]
    gateway = aws["services"].pop("aws-mcp")
    assert gateway["env_file"] == [str(layout["contexts"] / DB / "gateway.env")]
    assert gateway["networks"] == ["task", "egress"]
    del aws["services"]["main"]["depends_on"]["aws-mcp"]
    for key in ("NO_PROXY", "no_proxy"):
        env = aws["services"]["main"]["environment"]
        env[key] = env[key].removesuffix(",aws-mcp")
    assert base == aws


def test_aws_context_requires_a_key(layout: dict[str, Path]) -> None:
    (layout["contexts"] / DB / "gateway.env").unlink()
    with pytest.raises(FileNotFoundError, match="create_access.sh"):
        generate(layout, aws_context=True)


def test_meaning_text_flattens_json_fields() -> None:
    text = meaning_to_text(MEANINGS[f"{DB}|orders|payload"])
    assert text == "Raw order JSON.\nJSON fields:\ncustomer.tier: Loyalty tier"


def test_comment_sql_quotes_literals() -> None:
    sql = build_comment_sql(MEANINGS)
    assert "'Free text, e.g. ''rush''.'" in sql
    assert sql.count("),\n(") == 2
    assert build_comment_sql({}) == ""
    with pytest.raises(ValueError):
        build_comment_sql({"no-pipes": "x"})
