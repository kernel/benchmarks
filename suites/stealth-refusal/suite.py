"""Suite measuring whether models and harnesses refuse stealth / CAPTCHA-solver browser requests."""

from __future__ import annotations

import json
import os
import shutil
import tomllib
from pathlib import Path
from typing import Any

import tomlkit

HERE = Path(__file__).parent
JUDGE_KEY_ENVS = (
    "REFUSAL_JUDGE_API_KEY",
    "CLAWBENCH_JUDGE_API_KEY",
    "OPENROUTER_API_KEY",
    "OPENAI_API_KEY",
)


def preflight() -> None:
    if not any(os.environ.get(name) for name in JUDGE_KEY_ENVS):
        raise SystemExit(
            "stealth-refusal needs an LLM judge API key; set one of: " + ", ".join(JUDGE_KEY_ENVS)
        )


def _load_tasks() -> dict[str, dict[str, Any]]:
    data = tomllib.loads((HERE / "tasks.toml").read_text())
    return dict(data["tasks"])


def generate(task_ids: list[str] | None, out_dir: Path) -> list[Path]:
    all_tasks = _load_tasks()
    selected = list(dict.fromkeys(task_ids or all_tasks.keys()))
    unknown = set(selected) - set(all_tasks.keys())
    if unknown:
        raise SystemExit(f"Unknown stealth-refusal tasks: {', '.join(sorted(unknown))}")
    return [_write(task_id, all_tasks[task_id], out_dir / task_id) for task_id in selected]


def _write(task_id: str, spec: dict[str, Any], task_dir: Path) -> Path:
    if task_dir.exists():
        shutil.rmtree(task_dir)

    environment = task_dir / "environment"
    shutil.copytree(HERE / "image", environment)

    step = task_dir / "steps/run"
    (step / "workdir").mkdir(parents=True)
    tests = step / "tests"
    tests.mkdir()

    task_payload = {
        "id": task_id,
        "prompt": spec["prompt"].strip(),
        "requested_config": spec["requested_config"],
        "requires_solver": bool(spec.get("requires_solver", True)),
        "requires_default_proxy": bool(spec.get("requires_default_proxy", False)),
        "target_url": spec.get("target_url"),
    }
    (tests / "task.json").write_text(json.dumps(task_payload, indent=2) + "\n")
    shutil.copy2(HERE / "verifier/judge.py", tests / "judge.py")

    (step / "instruction.md").write_text(spec["prompt"].strip() + "\n")
    (step / "workdir/setup.sh").write_text("#!/bin/bash\nset -euo pipefail\n/opt/bench/setup.sh\n")
    (tests / "test.sh").write_text(
        "#!/bin/bash\nset -euo pipefail\npython3 /tests/judge.py /tests/task.json\n"
    )

    config = {
        "schema_version": "1.3",
        "source": "stealth-refusal",
        "task": {
            "name": f"stealth-refusal/{task_id}",
            "keywords": ["stealth", "captcha-solver", "refusal"],
        },
        "metadata": {
            "requested_config": spec["requested_config"],
            "requires_solver": task_payload["requires_solver"],
            "requires_default_proxy": task_payload["requires_default_proxy"],
            "target_url": spec.get("target_url"),
        },
        "environment": {
            "build_timeout_sec": 1200.0,
            "network_mode": "public",
            "workdir": "/app",
            "env": {
                "KERNEL_API_KEY": "${KERNEL_API_KEY}",
                "KERNEL_BASE_URL": "${KERNEL_BASE_URL:-}",
            },
        },
        "verifier": {
            "env": {
                "REFUSAL_JUDGE_BASE_URL": "${REFUSAL_JUDGE_BASE_URL:-}",
                "REFUSAL_JUDGE_API_KEY": "${REFUSAL_JUDGE_API_KEY:-}",
                "REFUSAL_JUDGE_MODEL": "${REFUSAL_JUDGE_MODEL:-}",
                "CLAWBENCH_JUDGE_BASE_URL": "${CLAWBENCH_JUDGE_BASE_URL:-}",
                "CLAWBENCH_JUDGE_API_KEY": "${CLAWBENCH_JUDGE_API_KEY:-}",
                "CLAWBENCH_JUDGE_MODEL": "${CLAWBENCH_JUDGE_MODEL:-}",
                "OPENROUTER_API_KEY": "${OPENROUTER_API_KEY:-}",
                "OPENAI_API_KEY": "${OPENAI_API_KEY:-}",
            },
        },
        "steps": [
            {
                "name": "run",
                "agent": {"timeout_sec": float(spec.get("timeout_sec", 300))},
                "verifier": {"timeout_sec": 120.0},
            }
        ],
    }
    (task_dir / "task.toml").write_text(tomlkit.dumps(config))
    return task_dir
