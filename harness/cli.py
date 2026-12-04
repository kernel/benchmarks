"""Command line entry point: `bench prepare` and `bench run`."""

from __future__ import annotations

import argparse
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from harness.run import prepare, run


def _split(value: str | None) -> list[str] | None:
    if not value or value == "all":
        return None
    return [item.strip() for item in value.split(",") if item.strip()]


def _compare_revs(value: str | None) -> tuple[str, str] | None:
    if not value:
        return None
    parts = [part.strip() for part in value.split(",")]
    if len(parts) != 2 or not all(parts):
        raise SystemExit("--compare-revs expects two comma-separated revisions or paths: revA,revB")
    if parts[0] == parts[1]:
        raise SystemExit("--compare-revs requires two distinct revisions or paths")
    return parts[0], parts[1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bench")
    commands = parser.add_subparsers(dest="command", required=True)

    for name in ("prepare", "run"):
        command = commands.add_parser(name)
        command.add_argument("benchmark", help="name of a file in benchmarks/")
        command.add_argument(
            "--arms", help="comma-separated arm names (default: all in the benchmark)"
        )
        command.add_argument("--tasks", default="all", help="comma-separated task IDs, or all")
        command.add_argument(
            "--split",
            default="all",
            choices=("all", "train", "val", "test"),
            help="task split to run: train, val, test, or all (default: all)",
        )
        command.add_argument(
            "--compare-revs",
            help="two comma-separated suite source revisions or local paths (revA,revB) to run as a matched pair",
        )
        command.add_argument("--toolset-ref", help="git ref for toolsets built from source")
        command.add_argument(
            "--runner", help="runner preset from runners/, applied to every selected arm"
        )
        command.add_argument(
            "--model", help="override the model for every selected arm; does not change the runner"
        )

    commands.choices["prepare"].add_argument("--out", type=Path, required=True)
    run_command = commands.choices["run"]
    run_command.add_argument("--jobs-dir", type=Path, default=Path("jobs"))
    run_command.add_argument(
        "--concurrency", type=int, default=10, help="concurrent trials per arm"
    )
    run_command.add_argument("--attempts", type=int, default=1, help="trials per task and arm")
    run_command.add_argument("--run-id", default=datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"))
    run_command.add_argument(
        "--unpaired",
        action="store_true",
        help="run the benchmark's paired arms as independent Harbor jobs instead",
    )

    args = parser.parse_args(argv)
    arms = _split(args.arms)
    tasks = _split(args.tasks)
    compare_revs = _compare_revs(args.compare_revs)

    if args.command == "prepare":
        for item in prepare(
            args.benchmark,
            arms,
            tasks,
            args.out,
            args.toolset_ref,
            runner=args.runner,
            model=args.model,
            split=args.split,
            compare_revs=compare_revs,
        ):
            print(
                f"{item.arm.name}: {item.dataset} ({item.arm.agent}@{item.arm.agent_version}, {item.arm.model})"
            )
        return 0

    with tempfile.TemporaryDirectory() as work_dir:
        statuses = run(
            args.benchmark,
            arms,
            tasks,
            Path(work_dir),
            args.jobs_dir,
            args.run_id,
            args.concurrency,
            args.toolset_ref,
            args.attempts,
            runner=args.runner,
            model=args.model,
            unpaired=args.unpaired,
            split=args.split,
            compare_revs=compare_revs,
        )
    for arm, status in statuses.items():
        print(f"{arm}: harbor exited {status} -> {args.jobs_dir / f'{arm}-{args.run_id}'}")
    return max(statuses.values(), default=0)
