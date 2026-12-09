"""Run a zero-API TSP-v2 probe against local developer or public suites.

Pass --solvers-json a solver manifest, a list, or an object with a solvers
list. A manifest identifies its interface via template_id, sets solver_id,
and includes hook_code. Additional frozen identity fields are verified.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import numpy as np

from agent_skill_loop.cvrp_workbench.tsp_obp import solve_tsp_nn_2opt
from agent_skill_loop.interface_design.blind_eval import paired_bootstrap_comparison
from agent_skill_loop.interface_design.blind_eval_m3 import holm_bonferroni_adjust
from agent_skill_loop.interface_design.contracts import sha256_text
from agent_skill_loop.interface_design.runtime import compile_hook_function
from agent_skill_loop.interface_design.templates import get_template_spec
from agent_skill_loop.interface_design.tsp_v2 import (
    CLASSIC_TSP_V2_PROGRAM,
    NATIVE_RAW_TSP_SEED,
    THEOREM_B2_ANALYTICAL_PROGRAM,
    TSP_NATIVE_RAW_TEMPLATE_KEY,
    TSP_V2_TEMPLATE_KEY,
)
from research_agent.contracts import atomic_write_text
from tools.eval_tsp_quality import (
    BOOTSTRAP_RESAMPLES,
    DEFAULT_SEED,
    DEV_SUITE,
    NN_BASELINE,
    REPO_CHAMPION,
    SUITES,
    Solver,
    _check_suite_access,
    _evaluate_instance,
    _repo_champion,
    load_tsp_quality_suite,
)

NATIVE_RAW = "native_raw_gls"
CLASSIC = "classic_tsp_v2"
THEOREM = "theorem_b2_tsp_v2"
BUILTINS = {
    NATIVE_RAW: {"template_id": TSP_NATIVE_RAW_TEMPLATE_KEY[0], "hook_code": NATIVE_RAW_TSP_SEED},
    CLASSIC: {"template_id": TSP_V2_TEMPLATE_KEY[0], "hook_code": CLASSIC_TSP_V2_PROGRAM},
    THEOREM: {"template_id": TSP_V2_TEMPLATE_KEY[0], "hook_code": THEOREM_B2_ANALYTICAL_PROGRAM},
}


def _load_manifests(path):
    if path is None:
        return {}
    payload = json.loads(path.read_bytes())
    if isinstance(payload, dict):
        payload = payload.get("solvers", [payload])
    if not isinstance(payload, list):
        raise ValueError("expected a solver roster")
    manifests = {}
    for entry in payload:
        if not isinstance(entry, dict):
            raise ValueError("expected a solver manifest object")
        manifest = entry.get("frozen_solver", entry)
        if not isinstance(manifest, dict):
            raise ValueError("expected a frozen solver object")
        name = entry.get("solver_id", manifest.get("solver_id"))
        if not isinstance(name, str) or not name.strip():
            raise ValueError("expected a solver_id")
        if name in (NN_BASELINE, REPO_CHAMPION, *BUILTINS) or name in manifests:
            raise ValueError(f"duplicate solver_id {name}")
        manifests[name] = manifest
    return manifests


def _run_hook(matrix, *, runner, hook, options, name):
    tour, meta = runner(matrix, hook, template_options=options)
    return tour, {**meta, "winning_rule": name}


def _split_budget(total, parts):
    base, rem = divmod(total, parts)
    return tuple(base + (1 if idx < rem else 0) for idx in range(parts))


def _run_portfolio(matrix, *, members, options, name):
    budgets = _split_budget(int(options["max_iterations"]), len(members))
    best_tour = None
    best_meta = {}
    best_length = float("inf")
    best_idx = 0
    total_iters = 0
    for idx, ((runner, hook), budget) in enumerate(zip(members, budgets, strict=True)):
        member_opts = {**options, "max_iterations": budget}
        tour, meta = runner(matrix, hook, template_options=member_opts)
        length = float(meta["best_cost"])
        total_iters += int(meta.get("iterations_completed", budget))
        if best_tour is None or length < best_length:
            best_tour = tour
            best_meta = meta
            best_length = length
            best_idx = idx
    return best_tour, {
        **best_meta,
        "best_cost": best_length,
        "iterations_completed": total_iters,
        "member_budgets": list(budgets),
        "winning_member": best_idx,
        "winning_rule": name,
    }


def _compile_solver(name, manifest, options):
    if manifest.get("kind") == "portfolio":
        raw_members = manifest.get("members")
        if not isinstance(raw_members, list) or not raw_members:
            raise ValueError(f"expected non-empty portfolio members for {name}")
        compiled_members = []
        provenance_members = []
        template_ids = []
        for idx, member in enumerate(raw_members):
            if not isinstance(member, dict):
                raise ValueError(f"invalid portfolio member {idx} for {name}")
            sub = _compile_solver(f"{name}_m{idx + 1}", member, options)
            compiled_members.append((sub.run.keywords["runner"], sub.run.keywords["hook"]))
            provenance_members.append(sub.provenance)
            template_ids.append(sub.provenance["template_id"])
        return Solver(
            partial(_run_portfolio, members=tuple(compiled_members), options=options, name=name),
            {
                "kind": "portfolio",
                "template_id": template_ids[0],
                "template_ids": sorted(set(template_ids)),
                "members": provenance_members,
            },
            uses_gls=True,
        )
    template_id = manifest.get("template_id")
    version = manifest.get("template_version", "v1")
    if (template_id, version) not in (TSP_V2_TEMPLATE_KEY, TSP_NATIVE_RAW_TEMPLATE_KEY):
        raise ValueError(f"unsupported TSP-v2 interface for {name}")
    spec = get_template_spec(template_id, version)
    code = manifest.get("hook_code")
    if not isinstance(code, str):
        raise ValueError(f"expected hook_code for {name}")
    digest = sha256_text(code)
    for field, expected in (
        ("template_source_sha256", spec.template_source_sha256),
        ("hook_name", spec.hook_name),
        ("problem_family", "tsp"),
        ("hook_code_sha256", digest),
    ):
        if field in manifest and manifest[field] != expected:
            raise ValueError(f"solver contract mismatch for {name}: {field}")
    hook = compile_hook_function(code, hook_name=spec.hook_name, expected_args=spec.hook_signature)
    return Solver(
        partial(_run_hook, runner=spec.runner, hook=hook, options=options, name=name),
        {
            "template_id": template_id,
            "template_version": version,
            "template_source_sha256": spec.template_source_sha256,
            "hook_code_sha256": digest,
        },
        uses_gls=True,
    )


def _solver_roster(selected, path, options):
    programs = {**BUILTINS, **_load_manifests(path)}
    names = dict.fromkeys((NN_BASELINE, *(selected or (REPO_CHAMPION, *programs))))
    solvers = {}
    for name in names:
        if name == NN_BASELINE:
            solvers[name] = Solver(solve_tsp_nn_2opt, {"max_2opt_passes": 200})
        elif name == REPO_CHAMPION:
            solvers[name] = _repo_champion()
        elif name in programs:
            solvers[name] = _compile_solver(name, programs[name], options)
        else:
            raise ValueError(f"unknown TSP-v2 solver {name}")
    return solvers


def _summarize(rows, solvers, seed):
    lengths = {name: np.array([row["solvers"][name]["tour_length"] for row in rows]) for name in solvers}
    reference = np.array([row["reference_objective"] for row in rows], dtype=np.float64)
    available = np.isfinite(reference) & (reference > 0.0)
    base_total = float(lengths[NN_BASELINE].sum())
    metrics = {}
    for name, values in lengths.items():
        durations = [row["solvers"][name]["solve_ms"] for row in rows]
        total = float(values.sum())
        metrics[name] = {
            "total_tour_length": total,
            "reduction_vs_nn_2opt_pct": 100.0 * (base_total - total) / base_total if base_total else None,
            "reference_count": int(available.sum()),
            "reference_equal_gap_pct": (
                float(100 * np.mean(values[available] / reference[available] - 1)) if available.any() else None
            ),
            "solve_ms_p50": float(np.median(durations)),
            "solve_ms_p95": float(np.percentile(durations, 95)),
        }
    pairs = [(name, NN_BASELINE) for name in solvers if name != NN_BASELINE]
    if THEOREM in solvers:
        pairs.extend((THEOREM, peer) for peer in (CLASSIC, NATIVE_RAW, REPO_CHAMPION) if peer in solvers)
    comparisons = {
        f"{name}_vs_{peer}": paired_bootstrap_comparison(
            lengths[name], lengths[peer], n_boot=BOOTSTRAP_RESAMPLES, seed=seed,
        )
        for name, peer in pairs
    }
    p_values = [result["wilcoxon_signed_rank"]["p_two_sided"] for result in comparisons.values()]
    for result, adjusted in zip(comparisons.values(), holm_bonferroni_adjust(p_values), strict=True):
        result["p_holm_wilcoxon"] = adjusted
    return {"solvers": metrics, "paired_comparisons": comparisons}


def evaluate_tsp_v2(
    suite_ids: Sequence[str] = (DEV_SUITE,), *, solver_ids: Sequence[str] | None = None,
    solvers_json: Path | None = None, max_iterations: int = 100, seed: int = DEFAULT_SEED,
    workers: int = 1, allow_final_test: bool = False, include_instances: bool = True,
):
    suite_ids = tuple(dict.fromkeys(suite_ids))
    for suite_id in suite_ids:
        _check_suite_access(suite_id, allow_final_test)
    if max_iterations < 0 or workers < 1 or seed < 0:
        raise ValueError("invalid TSP-v2 iteration budget, seed, or worker count")
    options = {"max_iterations": max_iterations, "seed": seed}
    solvers = _solver_roster(solver_ids, solvers_json, options)
    # Warm each selected engine once using trusted hooks and synthetic geometry.
    cities = np.random.default_rng(0).random((12, 2))
    warm = np.linalg.norm(cities[:, None] - cities[None, :], axis=2)
    warm_options = {"max_iterations": 1}
    warm_keys = set()
    for solver in solvers.values():
        if solver.uses_gls:
            if "template_ids" in solver.provenance:
                warm_keys.update(solver.provenance["template_ids"])
            else:
                warm_keys.add(solver.provenance["template_id"])
    for key in warm_keys:
        get_template_spec(key, "v1").runner(warm, template_options=warm_options)

    suites = {}
    for suite_id in suite_ids:
        suite = load_tsp_quality_suite(suite_id, allow_final_test=allow_final_test)
        run = partial(_evaluate_instance, convention=suite["distance_convention"], solvers=solvers)
        if workers == 1:
            rows = list(map(run, suite["instances"]))
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                rows = list(pool.map(run, suite["instances"]))
        result = {
            "split": suite["split"],
            "role": suite["role"],
            "distance_convention": suite["distance_convention"],
            "content_hash": suite["content_hash"],
            "instance_count": len(rows),
            **_summarize(rows, solvers, seed),
        }
        if include_instances:
            result["instances"] = rows
        suites[suite_id] = result
    return {
        "schema_version": "tsp-v2-eval/v1",
        "api_calls": 0,
        "max_iterations": max_iterations,
        "seed": seed,
        "workers": workers,
        "bootstrap_resamples": BOOTSTRAP_RESAMPLES,
        "solver_provenance": {name: solver.provenance for name, solver in solvers.items()},
        "suites": suites,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", "--suites", nargs="+", default=[DEV_SUITE], choices=SUITES)
    parser.add_argument("--solvers", nargs="+")
    parser.add_argument("--solvers-json", type=Path)
    parser.add_argument("--max-iterations", type=int, default=100)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--allow-final-test", action="store_true")
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    report = evaluate_tsp_v2(
        args.suite, solver_ids=args.solvers, solvers_json=args.solvers_json,
        max_iterations=args.max_iterations, seed=args.seed, workers=args.workers,
        allow_final_test=args.allow_final_test, include_instances=not args.summary,
    )
    document = json.dumps(report, indent=2, allow_nan=False) + "\n"
    if args.out is None:
        print(document, end="")
    else:
        atomic_write_text(args.out, document)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
