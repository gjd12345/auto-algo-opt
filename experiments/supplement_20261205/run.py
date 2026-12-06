"""Run the December supplement without writing to any historical experiment directory."""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

import cross_problem
import early_stop_replay
from agent_skill_loop.interface_design.contracts import FrozenInterfaceSolver
from research_agent.contracts import atomic_write_json, sha256_file
from tools import run_external_baselines_2026 as cvrp

BUDGETS = (500, 2000)
SEEDS = cross_problem.SEEDS
HISTORICAL = ROOT / "experiments/baselines_2026"


def _read(path: Path) -> dict:
    return json.loads(path.read_bytes())


def cvrp_offline(seed: int, budget_ms: int) -> dict:
    destination = HERE / "exp1_cvrp" / "offline" / f"seed_{seed}_{budget_ms}ms.json"
    roster = ROOT / "experiments/milestone3_2/roster_snapshots" / f"{seed}_checkpoint_400.json"
    champion = FrozenInterfaceSolver.from_dict(_read(roster))
    lock = ROOT / "experiments/milestone3_2/runs" / f"curve_s{seed}" / "checkpoints/frozen_checkpoint_400.json"
    checkpoint = _read(lock)
    if (champion.template_id, champion.template_version) != ("cvrp_ruin_recreate", "v1"):
        raise ValueError(f"unexpected_ruin_recreate_champion:{seed}")
    if champion.to_dict() != checkpoint["frozen_solver"] or checkpoint["settled_through_ordinal"] != 400:
        raise ValueError(f"ruin_recreate_champion_checkpoint_mismatch:{seed}")
    evolution_root = HERE / "exp1_cvrp" / "evolution"
    standard_exists = (cvrp._run_dir(evolution_root, "eoh", seed, "live") / "evolution.json").is_file()
    methods = {"eohs": HISTORICAL, "reevo": HISTORICAL}
    if standard_exists:
        methods["eoh"] = evolution_root
        destination = destination.with_name(destination.stem + "_with_eoh.json")
    if destination.is_file():
        return _read(destination)
    callbacks = {"ruin_recreate_champion": cvrp.safe_frozen_set_solver([champion], portfolio_size=1)}
    usage = checkpoint["usage_cutoff"]
    cost = {"ruin_recreate_champion": {"new_api_calls": 0, "historical_request_cap": 400,
                                       "requests": usage["attempted_requests"], "prompt_tokens": usage["input_tokens"],
                                       "completion_tokens": usage["output_tokens"],
                                       "roster_path": roster.relative_to(ROOT).as_posix(), "roster_sha256": sha256_file(roster)}}
    for method, source in methods.items():
        evolution = cvrp._load_finished_evolution(source, method, seed, "live")
        callbacks[method] = cvrp._winner_callback(evolution, safe_early_exit=True)
        cost[method] = cvrp._read_search_cost(cvrp._run_dir(source, method, seed, "live"), evolution)
    report = cvrp.evaluate_safe_external(cvrp._load_external(), callbacks, seed=seed, budget_ms=budget_ms)
    report.update({"search_cost": cost, "new_api_calls_during_benchmark": 0})
    atomic_write_json(destination, report)
    return report


def _historical(path: str, payload: dict) -> dict:
    return {"source": path, "sha256": sha256_file(ROOT / path), "evidence": payload}


def consolidate() -> dict:
    ablation_path = "experiments/trackb_wave1/star5/report.json"
    exact_k_path = "experiments/milestone6_wave3_c1_exact_k/c1_offline/c1_offline_430_report.json"
    ablation, exact_k = _read(ROOT / ablation_path), _read(ROOT / exact_k_path)
    fresh = {}
    for budget in BUDGETS:
        per_seed = {}
        for seed in SEEDS:
            path = HERE / "exp1_cvrp" / "offline" / f"seed_{seed}_{budget}ms.json"
            augmented = path.with_name(path.stem + "_with_eoh.json")
            if augmented.is_file():
                path = augmented
            if path.is_file():
                evidence = _read(path)
                per_seed[str(seed)] = {"source": path.relative_to(HERE).as_posix(), "source_sha256": sha256_file(path),
                                       "pooled": evidence["pooled"], "search_cost": evidence["search_cost"]}
        cross_seed = {}
        for lane in cvrp.FLEET_POLICIES:
            for denominator in ("overall", "common_completed"):
                for endpoint in ("strict", "anytime"):
                    groups = {}
                    for report in per_seed.values():
                        segment = report["pooled"][lane]
                        if endpoint == "anytime":
                            segment = segment["anytime"]
                        for arm, metrics in segment[denominator].items():
                            groups.setdefault(arm, []).append(metrics)
                    cross_seed[f"{lane}/{endpoint}/{denominator}"] = {
                        arm: {name: _seed_metric(name, measures) for name in (
                            "completion_rate", "relative_gap_pct", "mean_instance_gap_pct", "solve_ms_p50", "solve_ms_p95",
                        )} for arm, measures in groups.items()
                    }
        fresh[str(budget)] = {"per_seed": per_seed, "cross_seed": cross_seed, "expected_seed_count": len(SEEDS)}
    result = {
        "schema_version": "supplement-cvrp-3d/v1",
        "historical_guidance_ablation": _historical(ablation_path, {
            "quality": {cap: partitions["external_430"] for cap, partitions in ablation["quality"].items()},
            "realized_request_spend": ablation["realized_request_spend"],
        }),
        "historical_exact_k": _historical(exact_k_path, {
            "budgets_ms": {ms: {name: result["groups"][name] for name in ("full_430", "official_or_174")}
                           for ms, result in exact_k["budgets_ms"].items()},
        }),
        "fresh_safe_exit_benchmark": fresh,
        "denominator": "suite-level and full-430 common-completed intersections are computed within each seed",
    }
    atomic_write_json(HERE / "exp1_cvrp_3d_summary.json", result)
    return result


def _mean_sd(values: list) -> dict:
    numeric = [v for v in values if v is not None]
    return {"n_seeds": len(numeric), "mean": statistics.mean(numeric) if numeric else None,
            "sd": statistics.stdev(numeric) if len(numeric) > 1 else None}


def _seed_metric(name: str, rows: list[dict]) -> dict:
    metric = _mean_sd([r.get(name) for r in rows])
    if name.startswith("solve_ms_"):
        metric["any_seed_is_lower_bound"] = any(r.get(f"{name}_is_lower_bound") is True for r in rows)
    return metric


def manifest(*, mock: bool, endpoint: str, api_key_env: str) -> Path:
    mode = "mock" if mock else "live"
    seeds = SEEDS[:1] if mock else SEEDS
    python = [sys.executable] if mock or sys.version_info[:2] == (3, 11) else ["py", "-3.11"]
    cells = [{"id": f"{arm}_s{seed}", "cwd": str(ROOT),
              "command": [*python, str(HERE / "run.py"), "cross-cell", "--arm", arm,
                          "--seed", str(seed), "--endpoint", endpoint, "--api-key-env", api_key_env,
                          *(["--mock"] if mock else [])]}
             for seed in seeds for arm in cross_problem.ARMS]
    for seed in seeds:
        cells.append({"id": f"cvrp_eoh_s{seed}", "cwd": str(ROOT), "command": [
            *python, str(ROOT / "tools/run_external_baselines_2026.py"),
            "--output-dir", str(HERE / "exp1_cvrp/evolution"), "eoh", "--seed", str(seed),
            "--mode", mode, "--request-cap", "4" if mock else "100",
        ]})
    destination = HERE / f"mux_{mode}_manifest.json"
    atomic_write_json(destination, {"panes": cells})
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    for command in ("cross-cell", "cross-benchmark", "manifest"):
        sub = subs.add_parser(command)
        sub.add_argument("--mock", action="store_true")
        if command != "cross-benchmark":
            sub.add_argument("--endpoint", default=cvrp.PARATERA_ENDPOINT)
            sub.add_argument("--api-key-env", default="PARATERA_API_KEY")
        if command == "cross-cell":
            sub.add_argument("--arm", choices=cross_problem.ARMS, required=True)
            sub.add_argument("--seed", type=int, choices=SEEDS, required=True)
        if command == "cross-benchmark":
            sub.add_argument("--family", choices=cross_problem.PUBLIC, required=True)
    sub = subs.add_parser("cvrp-offline")
    sub.add_argument("--seed", type=int, choices=SEEDS, required=True)
    sub.add_argument("--budget-ms", type=int, choices=BUDGETS, required=True)
    for command in ("replay", "tsp-offline", "obp-stock-check", "consolidate"):
        subs.add_parser(command)
    args = parser.parse_args()
    if args.command == "cross-cell":
        result = cross_problem.run_cell(HERE, args.arm, args.seed, mock=args.mock,
                                        endpoint=args.endpoint, api_key_env=args.api_key_env)
        print(json.dumps(result["dev"]))
    elif args.command == "cross-benchmark":
        result = cross_problem.benchmark(HERE, args.family, mock=args.mock)
        print(json.dumps({k: v["instance_count"] for k, v in result["suites"].items()}))
    elif args.command == "manifest":
        print(manifest(mock=args.mock, endpoint=args.endpoint, api_key_env=args.api_key_env))
    elif args.command == "replay":
        result = early_stop_replay.run(ROOT, SEEDS)
        atomic_write_json(HERE / "exp1_early_stop_replay.json", result)
        print(json.dumps({k: v["policies"] for k, v in result["groups"].items()}))
    elif args.command == "tsp-offline":
        print(json.dumps(cross_problem.offline_tsp(ROOT, HERE)["tsplib_18"]["metrics"]))
    elif args.command == "obp-stock-check":
        print(json.dumps({k: v["overall"] for k, v in cross_problem.offline_obp_check(HERE)["suites"].items()}))
    elif args.command == "cvrp-offline":
        result = cvrp_offline(args.seed, args.budget_ms)
        print(json.dumps({"count": result["external_instance_count"], "search_cost": result["search_cost"]}))
    else:
        result = consolidate()
        print(json.dumps({k: len(v["per_seed"]) for k, v in result["fresh_safe_exit_benchmark"].items()}))


if __name__ == "__main__":
    main()
