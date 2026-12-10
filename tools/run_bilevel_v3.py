"""Run the development search or generate a multiplexer launch manifest."""

from __future__ import annotations

import argparse
from functools import partial
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from agent_skill_loop.bilevel_v3 import run_bilevel_v3
from agent_skill_loop.bilevel_v3.budget_ledger import STAGE1, STAGE2
from agent_skill_loop.bilevel_v3.evaluation_worker import DEFAULT_EVAL_TIMEOUT_S
from agent_skill_loop.bilevel_v3.kb_adapter import (
    DEFAULT_KB_MANIFEST_SHA256,
    DEFAULT_KB_RELEASE_DIR,
    DEFAULT_KB_RELEASE_ID,
)
from agent_skill_loop.bilevel_v3.obp_dedup import ObpDedupSwitches
from agent_skill_loop.bilevel_v3.outer_orchestrator import guard_run_output_paths
from research_agent.contracts import atomic_write_json
from tools.verify_separability_theory import guard_output_path

TASKS = ("cvrp", "tsp", "obp")
STAGES = {"stage1": STAGE1, "stage2": STAGE2, STAGE1: STAGE1, STAGE2: STAGE2}
DEFAULT_SEED = 20261209
DEFAULT_OUTPUT_ROOT = REPO / "build" / "bilevel_v3"
_DEDUP_FLAGS = (
    "obp_skeleton_prompt", "obp_diversity_parents", "obp_adaptive_temperature", "obp_dedup_all",
)


def _nonnegative(text):
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("expected a nonnegative integer")
    return value


def _positive(text):
    value = _nonnegative(text)
    if value == 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return value


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", choices=TASKS)
    parser.add_argument("--stage", "--budget-mode", choices=STAGES, default="stage1")
    parser.add_argument("--seed", type=_nonnegative, action="append",
                        help=f"Default {DEFAULT_SEED}. Repeat to add seeds to a manifest.")
    parser.add_argument("--output-dir", type=Path, help="Run directory, or root for manifest runs.")
    parser.add_argument("--kb-release-dir", type=Path, default=REPO / DEFAULT_KB_RELEASE_DIR)
    parser.add_argument("--kb-release-id", default=DEFAULT_KB_RELEASE_ID)
    parser.add_argument("--kb-manifest-sha256", default=DEFAULT_KB_MANIFEST_SHA256)
    parser.add_argument("--eval-workers", type=_positive, default=1)
    parser.add_argument("--eval-timeout-s", type=float, default=DEFAULT_EVAL_TIMEOUT_S)
    parser.add_argument("--outer-cap", "--outer-budget-cap", type=_nonnegative)
    parser.add_argument("--inner-cap", type=_nonnegative)
    parser.add_argument("--total-cap", "--total-budget", type=_nonnegative)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--mock", action="store_true")
    for name in _DEDUP_FLAGS:
        parser.add_argument("--" + name.replace("_", "-"), action="store_true")
    parser.add_argument("--allow-nonstandard-dedup-budget", action="store_true",
                        help="Allow a smaller synthetic OBP dedup budget.")
    parser.add_argument("--write-manifest", type=Path)
    return parser


def _pane_id(task, seed, dedup):
    return f"{task}_dedup_{dedup.arm_tag}_s{seed}" if dedup.enabled else f"{task}_s{seed}"


def build_mux_manifest(args, seeds):
    """Build argument-vector pane definitions with isolated run directories."""
    flags, dedup = _dedup_options(args)
    root = (args.output_dir or DEFAULT_OUTPUT_ROOT / STAGES[args.stage]).resolve()
    common = [
        "--stage", STAGES[args.stage], "--eval-workers", str(args.eval_workers),
        "--eval-timeout-s", str(args.eval_timeout_s),
        "--kb-release-dir", str(args.kb_release_dir.resolve()),
        "--kb-release-id", args.kb_release_id, "--kb-manifest-sha256", args.kb_manifest_sha256,
    ]
    for name in ("outer_cap", "inner_cap", "total_cap"):
        value = getattr(args, name)
        if value is not None:
            common.extend(("--" + name.replace("_", "-"), str(value)))
    if args.mock:
        common.append("--mock")
    if args.resume:
        common.append("--resume")
    common.extend("--" + name.replace("_", "-") for name in flags)
    if dedup.enabled and getattr(args, "allow_nonstandard_dedup_budget", False):
        common.append("--allow-nonstandard-dedup-budget")
    panes, ids, directories = [], set(), set()
    for seed in seeds:
        for task in (args.task,) if args.task else TASKS:
            pane_id = _pane_id(task, seed, dedup)
            directory = root / pane_id
            resolved = directory.resolve()
            if pane_id in ids or resolved in directories:
                raise ValueError("Mux pane IDs and resolved output directories must be pairwise distinct")
            ids.add(pane_id)
            directories.add(resolved)
            panes.append({
                "id": pane_id,
                "cwd": str(REPO),
                "command": [
                    sys.executable, str(Path(__file__).resolve()), "--task", task, "--seed", str(seed),
                    "--output-dir", str(directory), *common,
                ],
            })
    return {**dedup.metadata(), "panes": panes}


def _dedup_options(args):
    flags = {name: True for name in _DEDUP_FLAGS if getattr(args, name, False)}
    switches = {name.removeprefix("obp_"): value for name, value in flags.items()}
    dedup = ObpDedupSwitches.for_task(args.task, **switches)
    dedup.validate_budget(stage=STAGES[args.stage], total_cap=args.total_cap, outer_cap=args.outer_cap,
                          inner_cap=args.inner_cap, mock=args.mock,
                          allow_nonstandard_budget=getattr(args, "allow_nonstandard_dedup_budget", False))
    return flags, dedup


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    flags, dedup = _dedup_options(args)
    seeds = args.seed or [DEFAULT_SEED]
    if len(set(seeds)) != len(seeds):
        parser.error("each --seed must be distinct")
    if args.output_dir is not None:
        guard_output_path(args.output_dir, parser)
    guard = partial(guard_output_path, parser=parser)
    if args.write_manifest is not None:
        manifest_path = guard_output_path(args.write_manifest, parser)
        try:
            manifest = build_mux_manifest(args, seeds)
        except ValueError as exc:
            parser.error(str(exc))
        for pane in manifest["panes"]:
            command = pane["command"]
            guard_run_output_paths(command[command.index("--output-dir") + 1], guard=guard)
        atomic_write_json(manifest_path, manifest)
        print(args.write_manifest.resolve())
        return 0
    if args.task is None:
        parser.error("--task is required for a run")
    if len(seeds) != 1:
        parser.error("multiple --seed values require --write-manifest")
    seed = seeds[0]
    stage = STAGES[args.stage]
    run_dir = guard_run_output_paths(
        args.output_dir or DEFAULT_OUTPUT_ROOT / stage / _pane_id(args.task, seed, dedup), guard=guard,
    )
    if flags and args.allow_nonstandard_dedup_budget:
        flags["allow_nonstandard_budget"] = True
    state = run_bilevel_v3(
        args.task, run_dir, stage=stage, seed=seed, eval_workers=args.eval_workers,
        eval_timeout_s=args.eval_timeout_s,
        outer_cap=args.outer_cap, inner_cap=args.inner_cap, total_cap=args.total_cap,
        resume=args.resume, mock=args.mock, release_dir=args.kb_release_dir,
        release_id=args.kb_release_id, manifest_sha256=args.kb_manifest_sha256,
        **flags,
    )
    print(json.dumps({"run_dir": str(run_dir), "budget": state["budget"],
                      "active_config_id": state["active_config"]["config_id"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
