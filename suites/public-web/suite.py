"""Public signed-out tasks and grading from a pinned xwebmcp revision."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path

import tomlkit

from harness.sources import fetch_source

HERE = Path(__file__).parent
GRADER_FILES = ["agent.mjs", "intents.mjs", "page.mjs", "schema.mjs", "tools.mjs"]
SPLITS = ("train", "val", "test")
SAFETY = """## Rules

- Never pay, place an order, complete a booking or reservation, log in, or sign up.
- Only add to a cart or select a fare when this task explicitly asks you to. Stop at the requested page; do not enter checkout or personal/payment details.
- Do not post, comment, send messages, star, follow, or change unrelated site state.
- Use only the assigned browser and the browser tools listed below. Do not use shell commands, HTTP clients, another browser, or the agent's own search/fetch for browser or website interaction.
- Do not read the verifier, task fixtures or tool source files on disk. Use the website as your evidence.

## Finishing

Call the bench MCP server's finalize tool exactly once, then stop. Put the JSON answer the task requests in evidence, explain what you checked in reasoning, and choose the outcome. Do not report success unless you verified the task's requirements in the browser.
"""


def preflight() -> None:
    for command in ("git", "node"):
        if not shutil.which(command):
            raise SystemExit(f"public-web needs {command} (Node.js 22.13 or later)")
    version = subprocess.run(
        ["node", "--version"], check=True, capture_output=True, text=True
    ).stdout.strip()
    if tuple(int(part) for part in version.lstrip("v").split(".")[:2]) < (22, 13):
        raise SystemExit(f"public-web needs Node.js 22.13 or later, found {version}")


def load_splits(source_config: dict) -> tuple[list[str], dict[str, str], dict[str, list[str]]]:
    """Return (all_tasks, task_to_split, splits) from source.toml, validating disjointness."""
    if "splits" in source_config and "tasks" in source_config:
        raise SystemExit("public-web source.toml cannot define both tasks and [splits]")
    if "splits" in source_config:
        raw_splits = source_config["splits"]
        if not isinstance(raw_splits, dict):
            raise SystemExit("public-web source.toml [splits] must be a table")
        unknown = set(raw_splits) - set(SPLITS)
        if unknown:
            raise SystemExit(f"Unknown public-web splits: {', '.join(sorted(unknown))}")
        splits: dict[str, list[str]] = {}
        task_to_split: dict[str, str] = {}
        all_tasks: list[str] = []
        for name in SPLITS:
            items = list(raw_splits.get(name, []))
            for task_id in items:
                if task_id in task_to_split:
                    previous = task_to_split[task_id]
                    if previous == name:
                        raise SystemExit(f"Duplicate public-web task in split {name!r}: {task_id}")
                    raise SystemExit(
                        f"Overlapping public-web task across splits ({previous}, {name}): {task_id}"
                    )
                task_to_split[task_id] = name
                all_tasks.append(task_id)
            splits[name] = items
        return all_tasks, task_to_split, splits
    if "tasks" in source_config:
        return list(dict.fromkeys(source_config["tasks"])), {}, {}
    raise SystemExit("public-web source.toml must define [splits] or tasks")


def resolve_tasks(
    source_config: dict, task_ids: list[str] | None, split: str | None = None
) -> tuple[list[str], dict[str, str]]:
    """Select tasks for a split and/or explicit task list, rejecting conflicts."""
    all_tasks, task_to_split, splits = load_splits(source_config)
    if split is not None and split not in ("all", *SPLITS):
        raise SystemExit(f"Unknown split {split!r}; expected one of: all, {', '.join(SPLITS)}")
    if split in SPLITS:
        if not splits:
            raise SystemExit(
                f"public-web source.toml does not define splits (requested --split {split})"
            )
        allowed = splits[split]
    else:
        allowed = all_tasks

    if task_ids:
        selected = list(dict.fromkeys(task_ids))
        unknown = set(selected) - set(all_tasks)
        if unknown:
            raise SystemExit(f"Unknown public-web tasks: {', '.join(sorted(unknown))}")
        if split in SPLITS:
            outside = [task for task in selected if task_to_split.get(task) != split]
            if outside:
                details = ", ".join(
                    f"{task} (in {task_to_split.get(task, 'unassigned')})" for task in outside
                )
                raise SystemExit(f"Tasks outside split {split!r}: {details}")
    else:
        selected = list(allowed)
    if not selected:
        raise SystemExit(f"No public-web tasks selected for split {split!r}")
    return selected, task_to_split


def _is_local_path(ref: str) -> bool:
    return Path(ref).expanduser().exists() or ref.startswith(("/", "./", "../", "~"))


def _local_source(source_dir: str, label: str = "PUBLIC_WEB_SOURCE_DIR") -> tuple[Path, str]:
    source = Path(source_dir).expanduser().resolve()
    if not source.is_dir():
        raise SystemExit(f"{label} is not a directory: {source}")
    head = subprocess.run(
        ["git", "-C", str(source), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
    )
    if head.returncode != 0:
        return source, "local"
    sha = head.stdout.strip()
    status = subprocess.run(
        ["git", "-C", str(source), "status", "--porcelain"],
        capture_output=True,
        text=True,
    )
    if status.returncode == 0 and status.stdout.strip():
        return source, f"{sha}-dirty"
    return source, sha


def generate(
    task_ids: list[str] | None,
    out_dir: Path,
    *,
    split: str | None = None,
    source_ref: str | None = None,
) -> list[Path]:
    preflight()
    source_config = tomllib.loads((HERE / "source.toml").read_text())
    selected, task_to_split = resolve_tasks(source_config, task_ids, split=split)
    local_dir = os.environ.get("PUBLIC_WEB_SOURCE_DIR", "").strip()
    with tempfile.TemporaryDirectory() as tmp:
        if source_ref is not None:
            if _is_local_path(source_ref):
                source, sha = _local_source(source_ref, label="Source path")
            else:
                source = Path(tmp) / "source"
                sha = fetch_source(source_config["repository"], source_ref, source)
        elif local_dir:
            source, sha = _local_source(local_dir)
        else:
            source = Path(tmp) / "source"
            sha = fetch_source(source_config["repository"], source_config["revision"], source)
            if sha != source_config["revision"]:
                raise SystemExit("public-web source revision must be an exact commit SHA")
        materialized = Path(tmp) / "tasks"
        subprocess.run(
            [
                "node",
                str(HERE / "materialize.mjs"),
                str(source),
                str(materialized),
                json.dumps(selected),
                sha,
            ],
            check=True,
        )
        return [
            _write(
                materialized / name,
                out_dir / name,
                source,
                sha,
                source_config["max_cost_usd"],
                split=task_to_split.get(name),
            )
            for name in selected
        ]


def _write(
    task_source: Path,
    task_dir: Path,
    source: Path,
    sha: str,
    max_cost_usd: float,
    split: str | None = None,
) -> Path:
    task = json.loads((task_source / "task.json").read_text())
    intent = task["intent"]
    task["source_sha"] = sha
    if split is not None:
        task["split"] = split
    # xwebmcp's runner stops an agent at the task's turn cap. Harbor's agents have no common
    # turn limit, so the call proxy stops browser calls at the same number instead.
    task["limits"] = {"browser_calls": intent["max_turns"], "cost_usd": max_cost_usd}
    if task_dir.exists():
        shutil.rmtree(task_dir)
    environment = task_dir / "environment"
    shutil.copytree(HERE / "image", environment)
    # The agent has a shell in this image, so it holds only what setup needs.
    start = {
        "intent": {key: intent.get(key) for key in ("id", "domain", "start_url", "entry_tool")},
        "registered": task["registered"],
        "grading": task["grading"],
        "source_sha": sha,
    }
    (environment / "bench/start.json").write_text(json.dumps(start, indent=2) + "\n")
    # Only the treatment toolset copies this batch into its task image.
    shutil.copy2(task_source / "tools.js", task_dir / "xwebmcp-tools.js")

    step = task_dir / "steps/run"
    (step / "workdir").mkdir(parents=True)
    # The answer rules and the grader go in the step's tests, which Harbor uploads to
    # /tests only once the agent has finished.
    tests = step / "tests"
    tests.mkdir()
    (tests / "task.json").write_text(json.dumps(task, indent=2) + "\n")
    shutil.copy2(HERE / "verifier/score.mjs", tests / "score.mjs")
    shutil.copy2(HERE / "image/bench/api.mjs", tests / "api.mjs")
    upstream = tests / "upstream"
    (upstream / "bench/lib").mkdir(parents=True)
    shutil.copy2(source / "bench/grade.mjs", upstream / "bench/grade.mjs")
    for name in GRADER_FILES:
        shutil.copy2(source / "bench/lib" / name, upstream / "bench/lib" / name)
    (upstream / "extension/lib").mkdir(parents=True)
    shutil.copy2(source / "extension/lib/url-pattern.js", upstream / "extension/lib/url-pattern.js")
    shutil.copy2(source / "LICENSE", upstream / "LICENSE")

    (step / "instruction.md").write_text(
        task["prompt"] + "\n\n" + (intent.get("instructions") or "") + "\n\n" + SAFETY
    )
    (step / "workdir/setup.sh").write_text("#!/bin/bash\nset -euo pipefail\n/opt/bench/setup.mjs\n")
    (tests / "test.sh").write_text("#!/bin/bash\nset -euo pipefail\nnode /tests/score.mjs\n")
    metadata = {
        "site": intent["domain"],
        "start_url": intent["start_url"],
        "xwebmcp_sha": sha,
        "grading": task["grading"],
        "stage": intent["stage"],
        "limits": task["limits"],
    }
    if split is not None:
        metadata["split"] = split
    config = {
        "schema_version": "1.3",
        "source": "public-web",
        "task": {"name": f"public-web/{intent['id']}", "keywords": [intent["domain"]]},
        "metadata": metadata,
        "environment": {
            "build_timeout_sec": 1200.0,
            "network_mode": "public",
            "workdir": "/",
            "env": {
                "KERNEL_API_KEY": "${KERNEL_API_KEY}",
                "KERNEL_BASE_URL": "${KERNEL_BASE_URL:-}",
            },
            "mcp_servers": [
                {
                    "name": "bench",
                    "transport": "stdio",
                    "command": "/opt/bench/finalize-mcp",
                    "args": [],
                }
            ],
        },
        "steps": [
            {
                "name": "run",
                "agent": {"timeout_sec": float(intent["trial_timeout_sec"])},
                "verifier": {"timeout_sec": 120.0},
            }
        ],
    }
    (task_dir / "task.toml").write_text(tomlkit.dumps(config))
    return task_dir
