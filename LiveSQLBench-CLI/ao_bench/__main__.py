"""Build and serve one Auto-Ontology instance per LiveSQLBench database.

Each database gets its own compose project `ao-<db>` (compose.yaml): its own
store volume, its own network, and a source database that is the benchmark
database with its column meanings loaded as comments. Instances never share a
store, so no database's context can leak into another's.

    images                      build every image from one pinned Auto-Ontology commit
    build DB [DB ...] | --all   ingest + compile, one database at a time, then snapshot
    up DB / down DB             serve a built instance (no ingestion service) / stop it
    restore DB                  recreate an instance's store from its snapshot
    status                      list instances

State lives under data/ao_instances/ (gitignored): per database the generated
secrets (instance.env), the gateway's token (gateway.env), the source-database
init SQL, the store snapshot, and manifest.json recording how it was built.

Run from LiveSQLBench-CLI with OPENROUTER_API_KEY and NVIDIA_API_KEY set:

    uv run python -m ao_bench images --ao-repo ../../auto-ontology --ao-ref david
    uv run python -m ao_bench build --all
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import requests

HERE = Path(__file__).resolve().parent
CLI_ROOT = HERE.parent
sys.path.insert(0, str(CLI_ROOT / "adapters" / "livesqlbench"))
from column_comments import build_comment_sql, load_meanings  # noqa: E402

DATA_ROOT = CLI_ROOT / "data" / "livesqlbench-large-v1"
STATE_ROOT = CLI_ROOT / "data" / "ao_instances"
IMAGES_FILE = STATE_ROOT / "images.json"
COMPOSE_FILE = HERE / "compose.yaml"

GATEWAY_IMAGE = "lsb-ao-mcp-gateway:latest"
EGRESS_PROXY_IMAGE = "lsb-egress-proxy:latest"
PGVECTOR_IMAGE = "pgvector/pgvector:pg17"
ADMIN_EMAIL = "bench@livesqlbench.local"
HOST_PORT = os.environ.get("AO_HOST_PORT", "3100")
SERVE_SERVICES = ["postgres", "source-db", "auto-ontology", "auto-ontology-frontend"]


def log(message: str) -> None:
    print(f"[ao_bench {dt.datetime.now():%H:%M:%S}] {message}", flush=True)


def run(*args: str, env: dict[str, str] | None = None, capture: bool = False) -> str:
    result = subprocess.run(
        args, env=env, text=True, capture_output=capture, check=False
    )
    if result.returncode != 0:
        detail = f"\n{result.stderr}" if capture else ""
        raise SystemExit(
            f"Command failed ({result.returncode}): {' '.join(args)}{detail}"
        )
    return result.stdout if capture else ""


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    path.write_text(text, encoding="utf-8")


def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key] = value
    return values


def all_databases() -> list[str]:
    return sorted(
        path.name
        for path in DATA_ROOT.iterdir()
        if path.is_dir() and (path / f"{path.name}_column_meaning_base.json").exists()
    )


# --------------------------------------------------------------------------- images


def cmd_images(args: argparse.Namespace) -> None:
    ao_repo = Path(args.ao_repo).resolve()
    sha = run("git", "-C", str(ao_repo), "rev-parse", args.ao_ref, capture=True).strip()
    tag = f"lsb-{sha[:12]}"
    images = {
        "ao": f"auto-ontology:{tag}",
        "ao_frontend": f"auto-ontology-frontend:{tag}",
        "ao_mcp": f"auto-ontology-mcp:{tag}",
        "gateway": GATEWAY_IMAGE,
        "egress_proxy": EGRESS_PROXY_IMAGE,
    }

    # Build from a clean checkout of the commit, so the images are exactly it
    # whatever state the working tree is in.
    with tempfile.TemporaryDirectory(prefix="ao-src-") as tmp:
        src = Path(tmp) / "auto-ontology"
        run("git", "-C", str(ao_repo), "worktree", "add", "--detach", str(src), sha)
        try:
            log(f"Building Auto-Ontology {sha[:12]} images")
            run("docker", "build", "-t", images["ao"], str(src))
            run(
                "docker",
                "build",
                "-t",
                images["ao_frontend"],
                "--build-arg",
                "PYTHON_API_URL=http://auto-ontology:3001",
                str(src / "frontend"),
            )
            run("docker", "build", "-t", images["ao_mcp"], str(src / "mcp"))
        finally:
            run("git", "-C", str(ao_repo), "worktree", "remove", "--force", str(src))

    run(
        "docker",
        "build",
        "-t",
        images["gateway"],
        "--build-arg",
        f"AO_MCP_IMAGE={images['ao_mcp']}",
        str(HERE / "gateway"),
    )
    run("docker", "build", "-t", images["egress_proxy"], str(HERE / "egress_proxy"))

    run("docker", "pull", PGVECTOR_IMAGE)
    digest = run(
        "docker",
        "image",
        "inspect",
        "--format",
        "{{index .RepoDigests 0}}",
        PGVECTOR_IMAGE,
        capture=True,
    ).strip()
    images["pgvector"] = digest

    STATE_ROOT.mkdir(parents=True, exist_ok=True)
    IMAGES_FILE.write_text(
        json.dumps(
            {"ao_repo_ref": args.ao_ref, "ao_sha": sha, "images": images}, indent=2
        )
        + "\n",
        encoding="utf-8",
    )
    log(f"Images ready; recorded in {IMAGES_FILE}")


def load_images() -> dict[str, Any]:
    if not IMAGES_FILE.exists():
        raise SystemExit("No images recorded; run `python -m ao_bench images` first")
    return json.loads(IMAGES_FILE.read_text(encoding="utf-8"))


# ----------------------------------------------------------------------- instances


class Instance:
    def __init__(self, db: str) -> None:
        self.db = db
        self.dir = STATE_ROOT / db
        self.project = f"ao-{db}"
        self.secrets_file = self.dir / "instance.env"
        self.gateway_env = self.dir / "gateway.env"
        self.source_init = self.dir / "source_init"
        self.snapshot = self.dir / "ao_store.dump"
        self.manifest = self.dir / "manifest.json"
        self.compile_log = self.dir / "compile.log"
        self.base_url = f"http://127.0.0.1:{HOST_PORT}"

    # -- environment

    def ensure_secrets(self) -> dict[str, str]:
        if not self.secrets_file.exists():
            write_private(
                self.secrets_file,
                f"AO_AUTH_SECRET={secrets.token_urlsafe(48)}\n"
                f"AO_POSTGRES_PASSWORD={secrets.token_urlsafe(24)}\n"
                f"AO_ADMIN_EMAIL={ADMIN_EMAIL}\n"
                f"AO_ADMIN_PASSWORD={secrets.token_urlsafe(24)}\n",
            )
        return read_env_file(self.secrets_file)

    def compose_env(self) -> dict[str, str]:
        missing = [
            k for k in ("OPENROUTER_API_KEY", "NVIDIA_API_KEY") if not os.environ.get(k)
        ]
        if missing:
            raise SystemExit(f"Set {', '.join(missing)} in the environment")
        images = load_images()["images"]
        return {
            **os.environ,
            **self.ensure_secrets(),
            "LSB_DB": self.db,
            "AO_HOST_PORT": HOST_PORT,
            "AO_IMAGE": images["ao"],
            "AO_FRONTEND_IMAGE": images["ao_frontend"],
            "AO_PGVECTOR_IMAGE": images["pgvector"],
            "AO_SOURCE_INIT_DIR": str(self.source_init),
        }

    def compose(self, *args: str, capture: bool = False) -> str:
        return run(
            "docker",
            "compose",
            "-p",
            self.project,
            "-f",
            str(COMPOSE_FILE),
            *args,
            env=self.compose_env(),
            capture=capture,
        )

    def write_source_init(self) -> int:
        meanings_path = DATA_ROOT / self.db / f"{self.db}_column_meaning_base.json"
        meanings = load_meanings(meanings_path)
        self.source_init.mkdir(parents=True, exist_ok=True)
        (self.source_init / "db_name.txt").write_text(f"{self.db}\n", encoding="utf-8")
        (self.source_init / "preprocess.sql").write_text(
            build_comment_sql(meanings), encoding="utf-8"
        )
        return len(meanings)

    # -- HTTP

    def wait_http(self, timeout_s: float = 600) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                if requests.get(f"{self.base_url}/api/health", timeout=5).ok:
                    return
            except requests.RequestException:
                pass
            time.sleep(3)
        raise SystemExit(f"{self.db}: Auto-Ontology did not come up on {self.base_url}")

    def admin_session(self) -> requests.Session:
        creds = self.ensure_secrets()
        session = requests.Session()
        session.headers["Origin"] = f"http://localhost:{HOST_PORT}"
        response = session.post(
            f"{self.base_url}/api/auth/sign-in/email",
            json={
                "email": creds["AO_ADMIN_EMAIL"],
                "password": creds["AO_ADMIN_PASSWORD"],
            },
            timeout=30,
        )
        response.raise_for_status()
        return session

    def mint_token(self, session: requests.Session) -> str:
        response = session.post(
            f"{self.base_url}/api/api-tokens",
            json={"name": "livesqlbench-gateway"},
            timeout=30,
        )
        response.raise_for_status()
        body = response.json()
        token = body.get("token") or body.get("key")
        if not token:
            raise SystemExit(
                f"{self.db}: token response had no token field: {sorted(body)}"
            )
        return token

    def api(self, method: str, path: str, token: str, **kwargs: Any) -> Any:
        response = requests.request(
            method,
            f"{self.base_url}{path}",
            headers={"x-api-key": token},
            timeout=60,
            **kwargs,
        )
        response.raise_for_status()
        return response.json() if response.content else None

    # -- lifecycle

    def build(self, force: bool, timeout_hours: float, max_model_failures: int) -> None:
        if self.manifest.exists() and not force:
            log(f"{self.db}: already built ({self.manifest}); --force to rebuild")
            return

        log(f"{self.db}: starting from an empty store")
        # Nothing from an earlier build may outlive this one if it fails.
        for path in (self.manifest, self.gateway_env, self.snapshot, self.compile_log):
            path.unlink(missing_ok=True)
        self.compose("--profile", "compile", "down", "--volumes", "--remove-orphans")
        described = self.write_source_init()
        self.compose("up", "-d", "--wait", *SERVE_SERVICES)
        self.wait_http()

        token = self.mint_token(self.admin_session())
        # PII detection off before anything is ingested, then compilation on.
        self.api(
            "PUT", "/api/configurations/pii-detection", token, json={"enabled": False}
        )
        if (
            self.api("GET", "/api/configurations/pii-detection", token)["enabled"]
            is not False
        ):
            raise SystemExit(f"{self.db}: PII detection did not turn off")
        self.api(
            "PUT",
            "/api/configurations/semantic-compilation",
            token,
            json={"enabled": True},
        )

        started = dt.datetime.now(dt.timezone.utc)
        log(f"{self.db}: ingesting and compiling")
        self.compose("--profile", "compile", "up", "-d", "ingestion-service")
        status = self.wait_compiled(token, timeout_hours)

        # Freeze the instance: no further compilation, no ingestion service.
        self.api(
            "PUT",
            "/api/configurations/semantic-compilation",
            token,
            json={"enabled": False},
        )
        with self.compile_log.open("wb") as handle:
            self._compose_stream(
                ["--profile", "compile", "logs", "--no-color", "ingestion-service"],
                stdout=handle,
            )
        self.compose(
            "--profile", "compile", "rm", "--stop", "--force", "ingestion-service"
        )
        # Auto-Ontology falls back to deterministic output when a model call fails and
        # still reports success, so a run with any failed call is a failed build.
        failures = self.llm_failures()
        if sum(failures.values()) > max_model_failures:
            raise SystemExit(
                f"{self.db}: {sum(failures.values())} model call(s) failed during "
                f"compilation ({failures}), more than --max-model-failures "
                f"{max_model_failures}; see {self.compile_log}. "
                "Not marking the instance built."
            )

        terms = self.api("GET", "/api/terms", token)["terms"]
        databases = self.api("GET", "/api/datasources/dbs", token)
        counts = self.store_counts()
        write_private(
            self.gateway_env,
            "AUTO_ONTOLOGY_API_URL=http://auto-ontology-frontend:3000\n"
            f"AO_API_TOKEN={token}\n",
        )
        self.save_snapshot()
        self.manifest.write_text(
            json.dumps(
                {
                    "database": self.db,
                    "built_at": started.isoformat(),
                    "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    **load_images(),
                    "models": read_env_file(HERE / "models.env"),
                    "pii_detection_enabled": False,
                    "column_meanings_loaded": described,
                    "store_counts": counts,
                    "model_call_failures": failures,
                    "max_model_failures": max_model_failures,
                    "compilation_summary": self.compilation_summary(),
                    "terms": sorted(term["name"] for term in terms),
                    "datasources": databases,
                    "compilation_status": status,
                },
                indent=2,
                default=str,
            )
            + "\n",
            encoding="utf-8",
        )
        self.compose("down")
        log(f"{self.db}: built ({counts}, {sum(failures.values())} failed model calls)")

    def store_counts(self) -> dict[str, int]:
        """What compilation produced, counted in the store."""
        queries = {
            "tables": "SELECT count(*) FROM catalog_table",
            "columns": "SELECT count(*) FROM catalog_column",
            "columns_with_description": (
                "SELECT count(*) FROM catalog_column WHERE description IS NOT NULL"
            ),
            "terms": "SELECT count(*) FROM term",
            "tables_with_term": "SELECT count(DISTINCT table_id) FROM table__term",
            "column_attributes": "SELECT count(*) FROM column_attribute",
            "sql_attributes": "SELECT count(*) FROM sql_attribute",
        }
        sql = " UNION ALL ".join(f"({query})" for query in queries.values())
        out = self.compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "auto_ontology",
            "-d",
            "auto_ontology",
            "-Atc",
            sql,
            capture=True,
        )
        return dict(zip(queries, (int(line) for line in out.split()), strict=True))

    def llm_failures(self) -> dict[str, int]:
        """Model calls that produced nothing usable after every retry, by result type.

        Auto-Ontology reports these two ways: an exception that survived its retries
        is logged as an ERROR ("failed for X after 3 attempts"), and a reply that
        never parsed into the schema only as a WARNING on the last attempt ("LLM
        returned None for X on attempt 3/3"). Either way the caller falls back to
        deterministic output or skips the step.
        """
        patterns = (
            re.compile(
                r" ERROR auto_ontology\.utils\.llm_invoke: .*failed for (\w+) after"
            ),
            re.compile(r"LLM returned None for (\w+) on attempt (\d+)/\2\b"),
        )
        failures: collections.Counter[str] = collections.Counter()
        text = self.compile_log.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            for pattern in patterns:
                if match := pattern.search(line):
                    failures[match.group(1)] += 1
        return dict(failures)

    def compilation_summary(self) -> str | None:
        """The compiler's own one-line verdict, from the ingestion service log."""
        for line in self.compile_log.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines():
            if "Semantic calculation finished successfully" in line:
                return line.split("|", 1)[-1].strip()
        return None

    def wait_compiled(self, token: str, timeout_hours: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_hours * 3600
        last_report = 0.0
        while time.monotonic() < deadline:
            status = self.api("GET", "/api/semantic-compilation/status", token)
            if status.get("last_failure_at"):
                raise SystemExit(f"{self.db}: semantic compilation failed: {status}")
            if status.get("last_success_at") and not status.get("running"):
                return status
            if time.monotonic() - last_report > 300:
                log(f"{self.db}: compiling ({status})")
                last_report = time.monotonic()
            time.sleep(15)
        raise SystemExit(f"{self.db}: compilation did not finish in {timeout_hours}h")

    def _compose_stream(
        self, args: list[str], *, stdin: Any = None, stdout: Any = None
    ) -> None:
        """Run a compose command with a file on stdin or stdout (pg_dump/pg_restore)."""
        result = subprocess.run(
            ["docker", "compose", "-p", self.project, "-f", str(COMPOSE_FILE), *args],
            stdin=stdin,
            stdout=stdout,
            env=self.compose_env(),
            check=False,
        )
        if result.returncode != 0:
            raise SystemExit(
                f"{self.db}: {' '.join(args)} failed ({result.returncode})"
            )

    def save_snapshot(self) -> None:
        with self.snapshot.open("wb") as handle:
            self._compose_stream(
                [
                    "exec",
                    "-T",
                    "postgres",
                    "pg_dump",
                    "-U",
                    "auto_ontology",
                    "-d",
                    "auto_ontology",
                    "-Fc",
                ],
                stdout=handle,
            )
        log(
            f"{self.db}: snapshot {self.snapshot} ({self.snapshot.stat().st_size:,} bytes)"
        )

    def restore(self) -> None:
        if not self.snapshot.exists():
            raise SystemExit(f"{self.db}: no snapshot at {self.snapshot}")
        self.compose("--profile", "compile", "down", "--volumes", "--remove-orphans")
        self.compose("up", "-d", "--wait", "postgres")
        with self.snapshot.open("rb") as handle:
            self._compose_stream(
                [
                    "exec",
                    "-T",
                    "postgres",
                    "pg_restore",
                    "-U",
                    "auto_ontology",
                    "-d",
                    "auto_ontology",
                    "--no-owner",
                    "--exit-on-error",
                ],
                stdin=handle,
            )
        self.compose("down")
        log(f"{self.db}: restored from {self.snapshot}")

    def up(self) -> None:
        if not self.manifest.exists():
            raise SystemExit(
                f"{self.db}: not built; run `python -m ao_bench build {self.db}`"
            )
        self.write_source_init()
        self.compose("up", "-d", "--wait", *SERVE_SERVICES)
        self.wait_http()
        log(f"{self.db}: serving on network {self.project}")

    def down(self) -> None:
        self.compose("--profile", "compile", "down", "--remove-orphans")
        log(f"{self.db}: stopped (store kept)")


# ------------------------------------------------------------------------------ cli


def resolve_databases(args: argparse.Namespace) -> list[str]:
    known = all_databases()
    selected = known if getattr(args, "all", False) else args.databases
    unknown = sorted(set(selected) - set(known))
    if unknown:
        raise SystemExit(f"Unknown database(s): {', '.join(unknown)}")
    if not selected:
        raise SystemExit("Name at least one database, or pass --all")
    return selected


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m ao_bench", description=__doc__.splitlines()[0]
    )
    sub = parser.add_subparsers(dest="command", required=True)

    images = sub.add_parser(
        "images", help="build all images from one Auto-Ontology commit"
    )
    images.add_argument(
        "--ao-repo", required=True, help="path to the auto-ontology repository"
    )
    images.add_argument(
        "--ao-ref", default="HEAD", help="commit, branch or tag to build"
    )

    build = sub.add_parser("build", help="ingest and compile, one database at a time")
    build.add_argument("databases", nargs="*")
    build.add_argument("--all", action="store_true")
    build.add_argument(
        "--force", action="store_true", help="rebuild instances already built"
    )
    build.add_argument("--timeout-hours", type=float, default=6.0)
    build.add_argument(
        "--max-model-failures",
        type=int,
        default=3,
        help="model calls that may fail after all retries before the build fails "
        "(each manifest records its own count)",
    )

    for name in ("up", "down", "restore"):
        p = sub.add_parser(name)
        p.add_argument("databases", nargs="+")

    sub.add_parser("status")

    args = parser.parse_args()

    if args.command == "images":
        cmd_images(args)
    elif args.command == "build":
        failed: dict[str, str] = {}
        for db in resolve_databases(args):
            instance = Instance(db)
            try:
                instance.build(
                    force=args.force,
                    timeout_hours=args.timeout_hours,
                    max_model_failures=args.max_model_failures,
                )
            except SystemExit as exc:
                # Keep going with the next database; stop this one's stack.
                failed[db] = str(exc)
                log(f"{db}: FAILED: {exc}")
                instance.compose("--profile", "compile", "down", "--remove-orphans")
        if failed:
            raise SystemExit(
                f"{len(failed)} build(s) failed, rerun with --force: {' '.join(failed)}"
            )
    elif args.command in ("up", "down", "restore"):
        for db in resolve_databases(args):
            getattr(Instance(db), args.command)()
    elif args.command == "status":
        for db in all_databases():
            manifest = Instance(db).manifest
            state = "built" if manifest.exists() else "-"
            if manifest.exists():
                data = json.loads(manifest.read_text(encoding="utf-8"))
                counts = data.get("store_counts", {})
                state += (
                    f"  terms={counts.get('terms')}  tables={counts.get('tables')}"
                    f"  ao={str(data.get('ao_sha'))[:12]}"
                )
            print(f"{db:40} {state}")


if __name__ == "__main__":
    main()
