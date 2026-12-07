#!/usr/bin/env python3
"""Collect a Harbor LiveSQLBench job into a compact, versionable experiment folder.

Output (one folder per experiment):
  <date>_<dataset>_<variant>_<agent>_<model>_<effort>/
    manifest.json      run settings: agent, model, pricing, concurrency, notes
    summary.json       headline numbers derived from results.csv (+ wall clock)
    results.csv        one row per task
    predictions.jsonl  submitted SQL per task
    traces/<instance_id>.trajectory.json.gz

Ground-truth SQL and test cases are never copied: tests/task_payload.json is only read
for instance_id/database/category, and evaluator_stdout.txt only to classify the outcome.
"""

import argparse
import csv
import gzip
import json
import re
import shutil
import statistics
import sys
from datetime import datetime
from pathlib import Path

RESULT_FIELDS = [
    "instance_id", "database", "category", "reward", "outcome", "n_steps",
    "input_tokens", "cached_tokens", "output_tokens", "reasoning_tokens",
    "cost_usd", "agent_sec", "total_sec",
]


def parse_ts(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def seconds(phase):
    if not phase:
        return None
    start, end = parse_ts(phase.get("started_at")), parse_ts(phase.get("finished_at"))
    return round((end - start).total_seconds(), 1) if start and end else None


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def read_task_info(task_dir):
    """Read only non-secret fields from the task payload."""
    payload = read_json(task_dir / "tests" / "task_payload.json") or {}
    return {
        "instance_id": payload.get("instance_id"),
        "database": payload.get("selected_database"),
        "category": payload.get("category"),
    }


def read_prediction(trial_dir):
    """Extract the submitted pred.json from the verifier's debug dump."""
    debug = trial_dir / "verifier" / "debug.txt"
    if not debug.exists():
        return None
    text = debug.read_text(encoding="utf-8", errors="replace")
    marker = "--- pred.json ---"
    if marker not in text:
        return None
    try:
        return json.loads(text.split(marker, 1)[1].strip())
    except json.JSONDecodeError:
        return None


def classify(result, reward, prediction, trial_dir):
    exc = result.get("exception_info")
    if exc:
        exc_type = exc.get("exception_type", "") if isinstance(exc, dict) else str(exc)
        return "timeout" if "Timeout" in exc_type else "infra_error"
    if reward == 1:
        return "pass"
    if not prediction:
        return "no_output"
    stdout = trial_dir / "verifier" / "evaluator_stdout.txt"
    text = stdout.read_text(encoding="utf-8", errors="replace") if stdout.exists() else ""
    if re.search(r"Error executing|failed due to error:", text):
        return "sql_error"
    if "ex_base returned 0" in text:
        return "wrong_result"
    if "failed due to assertion error" in text:
        return "test_failed"
    return "fail_other"


def effort_label(agent_name, kwargs):
    if "reasoning_effort" in kwargs:
        return kwargs["reasoning_effort"] or "default"
    # Harbor's codex agent sends reasoning_effort=high when none is given.
    return "high" if agent_name == "codex" else "default"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--job", type=Path, required=True, help="Harbor job directory, e.g. jobs/<job-name>")
    parser.add_argument("--dataset", required=True, help="Short dataset name for the folder, e.g. large-v1")
    parser.add_argument("--variant", default="standard", help="Task variant name for the folder, e.g. standard, no-column-meanings")
    parser.add_argument("--notes", default="", help="Free text: what this variant changes, pricing source, etc.")
    parser.add_argument("--price-input", type=float, help="USD per 1M uncached input tokens")
    parser.add_argument("--price-cached", type=float, help="USD per 1M cached input tokens")
    parser.add_argument("--price-output", type=float, help="USD per 1M output tokens")
    parser.add_argument("--out", type=Path, required=True, help="Results root directory")
    parser.add_argument("--force", action="store_true", help="Overwrite an existing experiment folder")
    args = parser.parse_args()

    job_dir = args.job.resolve()
    harbor_root = job_dir.parent.parent  # task paths in result.json are relative to this
    job_config = read_json(job_dir / "config.json") or {}
    job_result = read_json(job_dir / "result.json") or {}

    agent_cfg = (job_config.get("agents") or [{}])[0]
    agent_name = agent_cfg.get("name", "unknown")
    model = agent_cfg.get("model_name") or "unknown"
    kwargs = agent_cfg.get("kwargs") or {}
    effort = effort_label(agent_name, kwargs)
    started = parse_ts(job_result.get("started_at"))
    finished = parse_ts(job_result.get("finished_at"))

    has_pricing = None not in (args.price_input, args.price_cached, args.price_output)

    exp_id = "_".join([
        started.strftime("%Y-%m-%d") if started else "undated",
        args.dataset, args.variant, agent_name, model.split("/")[-1], effort,
    ])
    exp_dir = args.out.resolve() / exp_id
    if exp_dir.exists():
        if not args.force:
            sys.exit(f"{exp_dir} already exists (use --force to overwrite)")
        shutil.rmtree(exp_dir)
    (exp_dir / "traces").mkdir(parents=True)

    rows, predictions = [], []
    agent_version = None
    for result_path in sorted(job_dir.glob("*/result.json")):
        trial_dir = result_path.parent
        result = read_json(result_path) or {}
        task_path = Path((result.get("task_id") or {}).get("path", ""))
        info = read_task_info(task_path if task_path.is_absolute() else harbor_root / task_path)
        instance_id = info["instance_id"] or result.get("task_name", trial_dir.name)

        rewards = (result.get("verifier_result") or {}).get("rewards") or {}
        reward = rewards.get("reward")
        reward = int(reward) if reward is not None else None
        prediction = read_prediction(trial_dir)

        agent_result = result.get("agent_result") or {}
        input_tokens = agent_result.get("n_input_tokens") or 0
        cached_tokens = agent_result.get("n_cache_tokens") or 0
        output_tokens = agent_result.get("n_output_tokens") or 0

        n_steps = reasoning_tokens = None
        trajectory_path = trial_dir / "agent" / "trajectory.json"
        if trajectory_path.exists():
            trajectory = read_json(trajectory_path) or {}
            metrics = trajectory.get("final_metrics") or {}
            n_steps = metrics.get("total_steps")
            reasoning_tokens = (metrics.get("extra") or {}).get("reasoning_output_tokens")
            agent_version = agent_version or (trajectory.get("agent") or {}).get("version")
            # mtime=0 keeps the gzip header fixed, so re-running doesn't change bytes in git
            with trajectory_path.open("rb") as src, gzip.GzipFile(exp_dir / "traces" / f"{instance_id}.trajectory.json.gz", "wb", mtime=0) as dst:
                shutil.copyfileobj(src, dst)

        cost = None
        if has_pricing:
            cost = round((
                (input_tokens - cached_tokens) * args.price_input
                + cached_tokens * args.price_cached
                + output_tokens * args.price_output
            ) / 1e6, 6)

        rows.append({
            "instance_id": instance_id,
            "database": info["database"],
            "category": info["category"],
            "reward": reward,
            "outcome": classify(result, reward, prediction, trial_dir),
            "n_steps": n_steps,
            "input_tokens": input_tokens,
            "cached_tokens": cached_tokens,
            "output_tokens": output_tokens,
            "reasoning_tokens": reasoning_tokens,
            "cost_usd": cost,
            "agent_sec": seconds(result.get("agent_execution")),
            "total_sec": seconds(result),
        })
        predictions.append({
            "instance_id": instance_id,
            "predicted_sql": (prediction or {}).get("predicted_sql"),
        })

    rows.sort(key=lambda r: r["instance_id"])
    predictions.sort(key=lambda p: p["instance_id"])

    with (exp_dir / "results.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=RESULT_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    with (exp_dir / "predictions.jsonl").open("w", encoding="utf-8") as f:
        for p in predictions:
            f.write(json.dumps(p, ensure_ascii=False) + "\n")

    totals = [r["total_sec"] for r in rows if r["total_sec"] is not None]
    summary = {
        "accuracy": round(sum(r["reward"] or 0 for r in rows) / len(rows), 4) if rows else None,
        "cost_usd": round(sum(r["cost_usd"] for r in rows), 2) if has_pricing else None,
        "tokens": {
            "input": sum(r["input_tokens"] for r in rows),
            "cached": sum(r["cached_tokens"] for r in rows),
            "output": sum(r["output_tokens"] for r in rows),
        },
        "latency_sec": {
            "mean": round(statistics.mean(totals), 1),
            "median": round(statistics.median(totals), 1),
            "max": max(totals),
        } if totals else None,
        "wall_clock": str(finished - started).split(".")[0] if started and finished else None,
    }
    (exp_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    manifest = {
        "experiment_id": exp_id,
        "notes": args.notes,
        "n_concurrent": (job_config.get("orchestrator") or {}).get("n_concurrent_trials"),
        "started_at": job_result.get("started_at"),
        "finished_at": job_result.get("finished_at"),
        "dataset": {"name": args.dataset, "n_tasks": len(rows)},
        "agent": {
            "name": agent_name,
            "version": agent_version,
            "model": model,
            "kwargs": kwargs,
        },
        "pricing_usd_per_1m": {
            "input": args.price_input,
            "cached_input": args.price_cached,
            "output": args.price_output,
        },
    }
    (exp_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    print(f"Wrote {exp_dir}")
    print(f"  tasks: {len(rows)}  accuracy: {summary['accuracy']}  wall clock: {summary['wall_clock']}")


if __name__ == "__main__":
    main()
