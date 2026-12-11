#!/usr/bin/env python3
"""Export a LiveSQLBench database as schema-only SQL plus column descriptions.

Reads the schema from the local livesqlbench-db-<db> Docker image (no rows) and
the descriptions from <db>_column_meaning_base.json, then writes:

    <out-dir>/<db>/schema.sql     tables, keys, indexes
    <out-dir>/<db>/comments.sql   COMMENT ON COLUMN for every described column
    <out-dir>/<db>/dictionary.csv the same descriptions, for AWS Context's
                                  "Upload data dictionaries"

Usage:
    DOCKER_CONTEXT=colima-livesqlbench python3 aws_context/export_schema.py solar_panel_large
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run(*args: str) -> str:
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode != 0:
        sys.exit(f"Command failed: {' '.join(args)}\n{result.stderr}")
    return result.stdout


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def quote_literal(text: str) -> str:
    # Valid because comments.sql sets standard_conforming_strings = on.
    return "'" + text.replace("'", "''") + "'"


def flatten(fields: object, path: str = "") -> list[str]:
    """Turn nested JSONB field meanings into 'a.b: meaning' lines."""
    if isinstance(fields, dict):
        lines: list[str] = []
        for key, value in fields.items():
            lines += flatten(value, f"{path}.{key}" if path else key)
        return lines
    return [f"{path}: {fields}"]


def meaning_to_text(meaning: object) -> str:
    if isinstance(meaning, str):
        return meaning.strip()
    if not isinstance(meaning, dict):
        raise ValueError(f"Unexpected column meaning: {meaning!r}")
    rest = dict(meaning)
    parts = [str(rest.pop("column_meaning", "")).strip()]
    fields = rest.pop("fields_meaning", {})
    lines = flatten(fields) + flatten(rest)
    if lines:
        parts.append("JSON fields:\n" + "\n".join(lines))
    return "\n".join(part for part in parts if part)


def clean_schema(dump: str) -> str:
    """Drop lines that older servers or Aurora would reject."""
    skip = ("\\restrict", "\\unrestrict", "SET transaction_timeout")
    return "".join(
        line for line in dump.splitlines(keepends=True) if not line.startswith(skip)
    )


def match_descriptions(
    db: str, columns: list[tuple[str, str]], meanings: dict[str, object]
) -> dict[tuple[str, str], str]:
    """Map each described (table, column) to its description text."""
    exact = set(columns)
    folded: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for table, column in columns:
        folded.setdefault((table.lower(), column.lower()), []).append((table, column))

    described: dict[tuple[str, str], str] = {}
    problems: list[str] = []
    for key, meaning in meanings.items():
        _, table, column = key.split("|")
        target = (table, column)
        if target not in exact:
            matches = folded.get((table.lower(), column.lower()), [])
            if len(matches) != 1:
                problems.append(f"{key}: {len(matches)} matching columns")
                continue
            target = matches[0]
        if target in described:
            problems.append(f"{key}: column already has a comment")
            continue
        described[target] = meaning_to_text(meaning)
    if problems:
        sys.exit(f"{db}: could not match every description:\n" + "\n".join(problems))
    return described


def build_comments(described: dict[tuple[str, str], str]) -> str:
    out = ["SET standard_conforming_strings = on;\n", "BEGIN;\n"]
    for (table, column), text in described.items():
        out.append(
            f"COMMENT ON COLUMN public.{quote_ident(table)}.{quote_ident(column)}"
            f" IS {quote_literal(text)};\n"
        )
    out.append("COMMIT;\n")
    return "".join(out)


def build_dictionary(described: dict[tuple[str, str], str]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["table_name", "column_name", "description"])
    for (table, column), text in described.items():
        writer.writerow([table, column, text])
    return out.getvalue()


def export(db: str, data_root: Path, out_dir: Path) -> None:
    meanings = json.loads(
        (data_root / db / f"{db}_column_meaning_base.json").read_text(encoding="utf-8")
    )
    container = f"lsb-export-{uuid.uuid4().hex[:8]}"
    template = f"{db}_template"
    run(
        "docker", "run", "-d", "--rm", "--name", container, "--network", "none",
        f"livesqlbench-db-{db}:latest", "sleep", "600",
    )
    try:
        run("docker", "exec", container, "bash", "-c", 'pg_ctl -D "$PGDATA" -w -l /tmp/pg.log start')
        schema = run(
            "docker", "exec", container, "pg_dump", "-U", "root", "-d", template,
            "--schema-only", "--no-owner", "--no-privileges", "--no-comments",
        )
        rows = run(
            "docker", "exec", container, "psql", "-U", "root", "-d", template, "-tAc",
            "SELECT json_build_array(c.relname, a.attname) FROM pg_attribute a "
            "JOIN pg_class c ON c.oid = a.attrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') "
            "AND a.attnum > 0 AND NOT a.attisdropped",
        )
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)

    columns = [tuple(json.loads(line)) for line in rows.splitlines() if line.strip()]
    described = match_descriptions(db, columns, meanings)

    target = out_dir / db
    target.mkdir(parents=True, exist_ok=True)
    (target / "schema.sql").write_text(clean_schema(schema), encoding="utf-8")
    (target / "comments.sql").write_text(build_comments(described), encoding="utf-8")
    (target / "dictionary.csv").write_text(build_dictionary(described), encoding="utf-8")
    tables = len({table for table, _ in columns})
    print(f"{db}: {tables} tables, {len(columns)} columns, {len(described)} descriptions -> {target}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("databases", nargs="+", help="e.g. solar_panel_large")
    parser.add_argument("--data-root", type=Path, default=ROOT / "data/livesqlbench-large-v1")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "data/aurora")
    args = parser.parse_args()
    for db in args.databases:
        export(db, args.data_root, args.out_dir)


if __name__ == "__main__":
    main()
