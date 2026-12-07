"""Unified runner for Virgo & AgentEvalV2 quantitative experiments."""

from __future__ import annotations

import argparse
import json
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from benchmarks.virgo_50.runner import _check_tag, _source_home, _virgo_command, run_tasks

from .exp_extensions import EXT_ARMS, EXT_TASK_IDS, build_extension_arm_tasks
from .tasks_hard import HARD_TASKS
from .tasks_orch_ab import ORCH_AB_ARMS, ORCH_AB_TASKS, build_orch_ab_arm_tasks


def _default_out_root() -> Path:
    return Path(tempfile.gettempdir()) / "virgo-experiments-runs"


def run_ext_suite(args: argparse.Namespace) -> dict[str, Any]:
    arms = tuple(args.arm) if args.arm else EXT_ARMS
    unknown = set(arms) - set(EXT_ARMS)
    if unknown:
        raise ValueError(f"Unknown ext arm(s): {sorted(unknown)}")
    selected_tasks = tuple(args.task) if args.task else EXT_TASK_IDS
    cmd = _virgo_command(args.virgo_python, args.virgo_cmd)
    out_root = Path(args.out_dir) if args.out_dir else _default_out_root() / "ext"
    results: dict[str, Any] = {"suite": "ext", "arms": {}}
    for arm in arms:
        tasks = build_extension_arm_tasks(arm, selected_tasks)
        tag = _check_tag(f"{args.run_tag}-{arm}" if args.run_tag else f"exp-ext-{arm}")
        group = args.group or f"exp-ext/{arm}"
        print(f"\n=== [Exp 1] Running arm={arm} ({len(tasks)} tasks, group={group}) ===", flush=True)
        summary = run_tasks(
            tasks,
            virgo_base_cmd=cmd,
            run_tag=tag,
            group_name=group,
            store_dir=args.store_dir,
            out_dir=out_root / arm,
            source_virgo_home=args.source_virgo_home,
            model=args.model,
            effort=args.effort,
            workers=args.workers,
            timeout_scale=args.timeout_scale,
            keep_temp=args.keep_temp,
        )
        results["arms"][arm] = summary
    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / "combined_summary.json").write_text(
        json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return results


def run_orch_ab_suite(args: argparse.Namespace) -> dict[str, Any]:
    arms = tuple(args.arm) if args.arm else ORCH_AB_ARMS
    unknown = set(arms) - set(ORCH_AB_ARMS)
    if unknown:
        raise ValueError(f"Unknown orch-ab arm(s): {sorted(unknown)}")
    if args.repeats < 1:
        raise ValueError("--repeats must be >= 1")
    task_ids = list(args.task) if args.task else [t.id for t in ORCH_AB_TASKS]
    unknown_tasks = set(task_ids) - {t.id for t in ORCH_AB_TASKS}
    if unknown_tasks:
        raise ValueError(f"Unknown orch-ab task(s): {sorted(unknown_tasks)}")
    cmd = _virgo_command(args.virgo_python, args.virgo_cmd)
    out_root = Path(args.out_dir) if args.out_dir else _default_out_root() / "orch-ab"
    rounds: list[dict[str, Any]] = []
    # Interleave A/B per task and per round with workers=1 so wall-clock timings remain clean.
    for task_id in task_ids:
        for round_idx in range(1, args.repeats + 1):
            for arm in arms:
                tasks = build_orch_ab_arm_tasks(arm, [task_id])
                prefix = args.run_tag or "orch-ab"
                tag = _check_tag(f"{prefix}-{arm}-r{round_idx}")
                group = args.group or f"exp-orch-ab/{arm}"
                print(
                    f"\n=== [Exp 4] task={task_id} round={round_idx}/{args.repeats} "
                    f"arm={arm} (group={group}, workers=1) ===",
                    flush=True,
                )
                summary = run_tasks(
                    tasks,
                    virgo_base_cmd=cmd,
                    run_tag=tag,
                    group_name=group,
                    store_dir=args.store_dir,
                    out_dir=out_root / f"{task_id}-{arm}-r{round_idx}",
                    source_virgo_home=args.source_virgo_home,
                    model=args.model,
                    effort=args.effort,
                    workers=1,
                    timeout_scale=args.timeout_scale,
                    keep_temp=args.keep_temp,
                )
                rounds.append(
                    {
                        "task_id": task_id,
                        "round": round_idx,
                        "arm": arm,
                        "run_tag": tag,
                        "group_name": group,
                        "summary": summary,
                    }
                )
    out_root.mkdir(parents=True, exist_ok=True)
    combined = {"suite": "orch-ab", "repeats": args.repeats, "rounds": rounds}
    (out_root / "combined_summary.json").write_text(
        json.dumps(combined, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return combined


def run_hard_suite(args: argparse.Namespace) -> dict[str, Any]:
    task_ids = set(args.task)
    unknown = task_ids - {t.id for t in HARD_TASKS}
    if unknown:
        raise ValueError(f"Unknown hard task(s): {sorted(unknown)}")
    tasks = [t for t in HARD_TASKS if not task_ids or t.id in task_ids]
    tag = _check_tag(args.run_tag or "hard-v1")
    group = args.group or f"virgo-hard/{tag}"
    cmd = _virgo_command(args.virgo_python, args.virgo_cmd)
    out_dir = Path(args.out_dir) if args.out_dir else _default_out_root() / "hard" / tag
    print(f"\n=== [Exp 3] Running hard suite ({len(tasks)} tasks, tag={tag}, group={group}) ===", flush=True)
    return run_tasks(
        tasks,
        virgo_base_cmd=cmd,
        run_tag=tag,
        group_name=group,
        store_dir=args.store_dir,
        out_dir=out_dir,
        source_virgo_home=args.source_virgo_home,
        model=args.model,
        effort=args.effort,
        workers=args.workers,
        timeout_scale=args.timeout_scale,
        keep_temp=args.keep_temp,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("ext", "orch-ab", "hard"), required=True)
    parser.add_argument("--arm", action="append", default=[])
    parser.add_argument("--task", action="append", default=[])
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--run-tag", default=None)
    parser.add_argument("--group", default=None)
    parser.add_argument("--store-dir", type=Path, default=None)
    parser.add_argument("--out-dir", type=Path, default=None)
    cmd = parser.add_mutually_exclusive_group()
    cmd.add_argument("--virgo-python", type=Path)
    cmd.add_argument("--virgo-cmd")
    parser.add_argument("--model", default=None)
    parser.add_argument("--effort", default=None)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--timeout-scale", type=float, default=1.0)
    parser.add_argument("--keep-temp", action="store_true")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--source-virgo-home", type=Path, default=_source_home())
    args = parser.parse_args(argv)

    if args.list:
        if args.suite == "ext":
            print("Arms:", ", ".join(EXT_ARMS))
            for tid in EXT_TASK_IDS:
                print(f"  {tid}")
        elif args.suite == "orch-ab":
            print("Arms:", ", ".join(ORCH_AB_ARMS))
            for task in ORCH_AB_TASKS:
                print(f"  {task.id}\t{task.title}")
        else:
            for task in HARD_TASKS:
                print(f"  {task.id}\t{task.category}\t{task.title}")
        return 0

    if args.suite == "ext":
        run_ext_suite(args)
    elif args.suite == "orch-ab":
        run_orch_ab_suite(args)
    else:
        run_hard_suite(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
