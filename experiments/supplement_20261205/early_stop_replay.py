"""Replay both stopping policies against the same settled request prefixes."""

from __future__ import annotations

import json
import sqlite3
import statistics
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from research_agent.contracts import AgentConfig, sha256_file
from research_agent.loop import evaluate_global_stopping_decision

POLICIES = ("naive_patience", "risk_bounded_beta_geom")


def replay(config: AgentConfig, candidates: list[dict]) -> dict:
    horizon = config.total_request_cap
    objectives = {row["global_ordinal"]: row["dev_penalized_mean"] for row in candidates}
    prefixes = [evaluate_global_stopping_decision(config, t=t, candidate_provenance=candidates)
                for t in range(horizon + 1)]
    final_ordinal = prefixes[-1]["incumbent_ordinal"]
    if not prefixes[-1]["top_tier"]:
        raise ValueError("replay requires a fully feasible terminal incumbent")
    final_objective = objectives[final_ordinal]
    peaks = [t for t in range(1, horizon + 1)
             if prefixes[t]["incumbent_ordinal"] != prefixes[t - 1]["incumbent_ordinal"]]
    comparisons = {}
    for policy in POLICIES:
        settings = replace(config, global_early_stop_mode=policy, global_early_stop_patience=24)
        decision = next((result for t in range(1, horizon)
                         if (result := evaluate_global_stopping_decision(
                             settings, t=t, candidate_provenance=candidates))["stop"]), prefixes[-1])
        stop = decision["t"]
        objective = objectives[decision["incumbent_ordinal"]]
        regret = max(0.0, objective - final_objective)
        missed_peaks = [t for t in peaks if t > stop]
        comparisons[policy] = {
            "stop_ordinal": stop,
            "saved_calls": horizon - stop,
            "saved_calls_pct": 100 * (horizon - stop) / horizon,
            "killed_peaks": len(missed_peaks),
            "killed_peak_ordinals": missed_peaks,
            "missed_final_peak": final_ordinal > stop,
            "missed_regret": regret,
            "missed_regret_pct": 100 * regret / abs(final_objective) if final_objective else None,
            "objective_at_stop": objective,
            "predictive_probability_of_improvement": decision["q_t"],
        }
    return {"full_requests": horizon, "full_objective": final_objective,
            "full_best_ordinal": final_ordinal, "incumbent_update_ordinals": peaks, "policies": comparisons}


def _load_complete(run_dir: Path) -> tuple[AgentConfig, list[dict], dict]:
    config = AgentConfig.from_dict(json.loads((run_dir / "agent_config.json").read_bytes()))
    summary = json.loads((run_dir / "research_summary.json").read_bytes())
    ledger = run_dir / "agent_budget.sqlite3"
    wal = ledger.with_name(ledger.name + "-wal")
    if (summary["final_phase"] not in {"completed", "budget_stopped"}
            or config.global_early_stop_mode != "off" or config.basin_restart_on_stagnation
            or not ledger.is_file()
            or (wal.is_file() and wal.stat().st_size != 0) or ledger.with_name(ledger.name + "-journal").exists()):
        raise ValueError(f"ineligible_replay_trajectory:{run_dir.name}")
    with closing(sqlite3.connect(ledger.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        request_rows = db.execute(
            "SELECT idx, state FROM budget_requests WHERE run_id=? ORDER BY idx", (config.run_id,),
        ).fetchall()
        candidates = [dict(row) for row in db.execute(
            """SELECT global_ordinal, purpose, generation_status, eligible, dev_all_feasible,
               dev_completion_rate, dev_penalized_mean FROM candidate_provenance
               WHERE run_id=? ORDER BY global_ordinal""", (config.run_id,),
        )]
        seal = db.execute(
            """SELECT state, payload_sha256, settled_through_ordinal, winner_source_ordinal
               FROM milestone_checkpoints WHERE run_id=? AND ckpt_budget=?""",
            (config.run_id, config.total_request_cap),
        ).fetchone()
    expected = config.total_request_cap
    checkpoint = run_dir / "checkpoints" / f"frozen_checkpoint_{expected}.json"
    if ([row["idx"] for row in request_rows] != list(range(1, expected + 1))
            or any(row["state"] in {"sent", "reserved"} for row in request_rows)
            or not seal or tuple(seal)[:3] != ("sealed", sha256_file(checkpoint), expected)
            or any(row["generation_status"] == "pending" for row in candidates)):
        raise ValueError(f"unsettled_replay_trajectory:{run_dir.name}")
    return config, candidates, {"ledger_sha256": sha256_file(ledger), "sealed_best_ordinal": seal[3]}


def run(root: Path, seeds: tuple[int, ...]) -> dict:
    groups = {
        "no_early_stop_100": [root / "experiments/milestone6_wave2_c2_b1/b1_live" /
                              f"m6_b1_no_early_stop_s{seed}" for seed in seeds],
        "budget_curve_400": [root / "experiments/milestone3_2/runs" / f"curve_s{seed}" for seed in seeds],
    }
    result = {}
    for group, directories in groups.items():
        rows = []
        policy_settings = []
        for directory in directories:
            config, candidates, evidence = _load_complete(directory)
            row = replay(config, candidates)
            if row["full_best_ordinal"] != evidence["sealed_best_ordinal"]:
                raise ValueError(f"replay_champion_disagrees_with_seal:{directory.name}")
            rows.append({"seed": config.search_seed, "source": directory.relative_to(root).as_posix(),
                         **evidence, **row})
            policy_settings.append({key: value for key, value in config.to_dict().items() if key.startswith("risk_stop_")})
        if any(settings != policy_settings[0] for settings in policy_settings[1:]):
            raise ValueError(f"replay_policy_settings_mismatch:{group}")
        result[group] = {"per_seed": rows, "policy_settings": {"patience": 24, **policy_settings[0]}, "policies": {
            policy: {
                "mean_saved_calls_pct": statistics.mean(r["policies"][policy]["saved_calls_pct"] for r in rows),
                "killed_peaks": sum(r["policies"][policy]["killed_peaks"] for r in rows),
                "mean_missed_regret_pct": statistics.mean(r["policies"][policy]["missed_regret_pct"] for r in rows),
            } for policy in POLICIES
        }}
    return {
        "schema_version": "supplement-early-stop-replay/v1",
        "policy_evaluator": "production stopping formula applied at each settled physical-request prefix",
        "replay_timing": "hypothetical prefix-by-prefix intervention; deployed decisions may occur at later round boundaries",
        "request_denominator": "reserved physical request slots including failed and unknown attempts",
        "killed_peaks_definition": "strict incumbent replacements after hypothetical stop on the same trajectory",
        "missed_regret_pct_denominator": "absolute full-trajectory best objective",
        "excluded_from_replay": "truncated runs and alternate search arms",
        "api_calls": 0,
        "groups": result,
    }
