"""Analyze identity-checked score projections and the shared request ledger."""

from __future__ import annotations

import itertools
import math
import statistics
from collections import Counter, defaultdict
from typing import Iterable, Mapping

import numpy as np

from agent_skill_loop.interface_design.blind_eval import paired_wilcoxon_signed_rank
from agent_skill_loop.interface_design.blind_eval_m3 import holm_bonferroni_adjust

from . import ARMS, PROTOCOL, SEEDS, digest

OUTER = {"planner", "reflection"}
INNER = {"eoh_probe", "eoh_generation", "eoh_repair"}
FLEETS = tuple(PROTOCOL["metrics"]["fleets"])
OUTCOMES = tuple(PROTOCOL["metrics"]["outcomes"])
DENOMINATORS = tuple(PROTOCOL["metrics"]["denominators"])


def number(value):
    if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value):
        return value
    return None


def usage(records: Iterable[Mapping]) -> dict:
    rows = list(records)
    request_ids = [row["request_id"] for row in rows]
    if len(request_ids) != len(set(request_ids)):
        raise ValueError("duplicate_physical_request")
    if any(row["purpose"] not in OUTER | INNER for row in rows):
        raise ValueError("unknown_request_purpose")

    def measured(values):
        known = [value for value in values if value is not None]
        return {"value": sum(known) if len(known) == len(values) else None,
                "known_subtotal": sum(known), "known_attempts": len(known),
                "missing_attempts": len(values) - len(known)}

    def summarize(selected):
        prompt = [number(row.get("input_tokens")) for row in selected]
        completion = [number(row.get("output_tokens")) for row in selected]
        return {
            "attempts": len(selected), "sent": sum(bool(row.get("sent_at_utc")) for row in selected),
            "states": dict(Counter(row["state"] for row in selected)),
            "retries": sum((row.get("retry_index") or 0) > 0 for row in selected),
            "prompt_tokens": measured(prompt), "completion_tokens": measured(completion),
            "total_tokens": measured([a + b if a is not None and b is not None else None
                                      for a, b in zip(prompt, completion, strict=True)]),
            "estimated_cost_usd": measured([number(row.get("estimated_cost_usd")) for row in selected]),
            "served_models": dict(Counter(row["served_model"] for row in selected if row.get("served_model"))),
        }

    return {"total": summarize(rows), "outer": summarize([r for r in rows if r["purpose"] in OUTER]),
            "inner": summarize([r for r in rows if r["purpose"] in INNER])}


def quantiles(observed: Iterable[float], *, n: int, deadline: float) -> dict:
    values = sorted(observed)
    if len(values) > n or any(value < 0 or value > deadline for value in values):
        raise ValueError("invalid_deadline_observations")
    result = {"n": n, "censored": n - len(values)}
    for pct in (50, 95):
        index = math.ceil(n * pct / 100) - 1
        identified = index >= 0 and index < len(values)
        value = values[index] if identified else None
        result[f"p{pct}_ms"] = value
        result[f"p{pct}_lower_bound_ms"] = value if identified else deadline if n else None
    return result


def score_projection(instance: Mapping, raw: Mapping, *, fleet: str, deadline_ms: int,
                     suite_id: str) -> dict:
    """Copy only scalar scores and timing facts out of the evaluator."""
    suffix = "" if fleet == "free_fleet" else "_exact_k"
    reference = number(instance.get("reference_objective"))
    if reference is None or reference <= 0:
        raise ValueError("missing_positive_reference")
    strict = number(raw.get(f"returned_before_deadline{suffix}_objective"))
    feasible = number(raw.get(f"feasible_before_deadline{suffix}_objective"))
    solve = number(raw.get("solve_ms"))
    feasible_ms = number(raw.get(f"first_feasible_before_deadline{suffix}_ms"))
    if raw.get(f"returned_before_deadline{suffix}") is not True or solve is None or solve > deadline_ms:
        strict = None
    if raw.get(f"feasible_before_deadline{suffix}") is not True or feasible_ms is None or feasible_ms > deadline_ms:
        feasible, feasible_ms = None, None
    if strict is not None and feasible is None:
        raise ValueError("strict_return_missing_verified_incumbent")
    return {
        "instance_id": instance["instance_id"], "source_suite": suite_id,
        "stratum": str(instance.get("cell", suite_id)) if suite_id == PROTOCOL["suites"]["blind"]["id"] else suite_id,
        "reference": reference, "reference_kind": instance.get("reference_kind"),
        "target_k": instance["k_vehicles"], "target_k_source": instance["exact_k_target_source"],
        "strict_return": strict, "feasible_before_deadline": feasible,
        "solve_ms": solve if solve is not None and solve <= deadline_ms and not raw.get("solve_censored") else None,
        "first_feasible_ms": feasible_ms, "postprocess_ran": raw.get("final_postprocess_ran"),
        "timed_profile": raw.get("timed_profile"),
    }


def pair_arms(rows: Iterable[Mapping]) -> dict[str, dict[str, Mapping]]:
    cells: dict[str, dict[str, Mapping]] = {arm: {} for arm in ARMS}
    for row in rows:
        arm, key = row["arm"], row["instance_id"]
        if arm not in cells or key in cells[arm]:
            raise ValueError("duplicate_or_unknown_arm_instance")
        cells[arm][key] = row
    keys = set(cells["A"])
    if not keys or any(set(cell) != keys for cell in cells.values()):
        raise ValueError("unpaired_instance_roster")
    for key in keys:
        identity = {(cells[arm][key]["source_suite"], cells[arm][key]["stratum"],
                     cells[arm][key]["reference"], cells[arm][key]["reference_kind"],
                     cells[arm][key]["target_k"], cells[arm][key]["target_k_source"]) for arm in ARMS}
        if len(identity) != 1:
            raise ValueError("paired_reference_or_strata_mismatch")
    return cells


def paired_test(candidate, control, strata, *, seed: int, draws: int = 10000) -> dict:
    if len(candidate) != len(control) or len(candidate) != len(strata):
        raise ValueError("unequal_paired_input")
    if not candidate:
        return {"n_pairs": 0, "mean_difference": None, "bootstrap_ci95": None, "p": None}
    statistic = paired_wilcoxon_signed_rank(candidate, control)
    differences = np.asarray(candidate, dtype=float) - np.asarray(control, dtype=float)
    if not np.all(np.isfinite(differences)):
        raise ValueError("nonfinite_paired_difference")
    rng = np.random.default_rng(seed)
    bootstrap_sums = np.zeros(draws)
    groups = defaultdict(list)
    for index, stratum in enumerate(strata):
        groups[stratum].append(index)
    for _, indices in sorted(groups.items()):
        values = differences[indices]
        sample = rng.integers(0, len(values), size=(draws, len(values)))
        bootstrap_sums += values[sample].sum(axis=1)
    interval = np.quantile(bootstrap_sums / len(differences), (0.025, 0.975))
    return {"n_pairs": len(candidate), "mean_difference": float(differences.mean()),
            "bootstrap_ci95": [float(bound) for bound in interval], "bootstrap_resamples": draws,
            "p": statistic["p_two_sided"], "wilcoxon": statistic}


def holm(rows: list[dict]) -> None:
    adjusted = holm_bonferroni_adjust([1.0 if row["p"] is None else row["p"] for row in rows])
    for row, value in zip(rows, adjusted, strict=True):
        row["p_holm"] = None if row["p"] is None else value


def seed_summary(values) -> dict:
    present = [value for value in values if value is not None]
    return {"by_seed": list(values), "n": len(present),
            "mean": statistics.mean(present) if present else None,
            "variance": statistics.variance(present) if len(present) > 1 else None,
            "std": statistics.stdev(present) if len(present) > 1 else None,
            "range": [min(present), max(present)] if present else None}


def _test_rows(fitness: dict, keys: list[str], strata: list[str], seed: int, draws: int) -> list[dict]:
    return [{"seed": seed, "contrast": f"C-{arm}",
             **paired_test([fitness["C"][key] for key in keys], [fitness[arm][key] for key in keys],
                           strata, seed=seed, draws=draws)} for arm in ("A", "B")]


def summarize_scores(rows: list[dict], *, mode: str, draws: int = 10000) -> dict:
    groups = defaultdict(list)
    for row in rows:
        groups[(row["suite"], row["checkpoint"], row["deadline_ms"], row["fleet"], row["seed"])].append(row)
    families = defaultdict(list)
    endpoints = []
    for (suite, checkpoint, deadline, fleet, seed), part in sorted(groups.items()):
        cells = pair_arms(part)
        ids = sorted(cells["A"])
        strata = {key: str(cells["A"][key]["stratum"]) for key in ids}
        endpoint = {"suite": suite, "checkpoint": checkpoint, "deadline_ms": deadline, "fleet": fleet, "seed": seed}
        endpoints.append({**endpoint, "by_arm": {
            arm: {**{f"{outcome}_rate": sum(row[outcome] is not None for row in arm_rows.values()) / len(ids)
                      for outcome in OUTCOMES},
                  **{field: quantiles((row[field] for row in arm_rows.values() if row[field] is not None),
                                      n=len(ids), deadline=deadline)
                     for field in ("solve_ms", "first_feasible_ms")}}
            for arm, arm_rows in cells.items()
        }})
        for outcome in OUTCOMES:
            completed = {arm: {key: float(cells[arm][key][outcome] is not None) for key in ids} for arm in ARMS}
            completion_tests = _test_rows(completed, ids, [strata[key] for key in ids], seed, draws)
            for test in completion_tests:
                test.update(endpoint, outcome=outcome, denominator="all", metric="completion_rate")
            families[suite, checkpoint, deadline, fleet, outcome, "all", "completion_rate"].extend(completion_tests)
            common = [key for key in ids if all(completed[arm][key] for arm in ARMS)]
            for denominator, metric in itertools.product(DENOMINATORS, ("tour_length", "relative_gap_pct")):
                keys = common if denominator == "common_completed" else ids
                fitness = {arm: {} for arm in ARMS}
                summaries = {}
                for arm in ARMS:
                    for key in keys:
                        row = cells[arm][key]
                        obj, ref = row[outcome], row["reference"]
                        value = obj if obj is not None else 2 * ref
                        fitness[arm][key] = value if metric == "tour_length" else 100 * (value / ref - 1)
                    summaries[arm] = {
                        "mean": statistics.mean(fitness[arm].values()) if keys else None,
                        "n": len(keys), "failures": sum(not completed[arm][key] for key in keys),
                        "above_2x_reference": sum(cells[arm][key][outcome] is not None and
                                                  cells[arm][key][outcome] > 2 * cells[arm][key]["reference"]
                                                  for key in keys),
                    }
                for test in _test_rows(fitness, keys, [strata[key] for key in keys], seed, draws):
                    test.update(endpoint, outcome=outcome, denominator=denominator, metric=metric, by_arm=summaries)
                    families[suite, checkpoint, deadline, fleet, outcome, denominator, metric].append(test)
    primary = PROTOCOL["metrics"]["primary_holm_family"]
    primary_key = (primary["suite"], PROTOCOL[mode]["total_requests"], primary["deadline_ms"],
                   primary["fleet"], primary["outcome"], primary["denominator"], primary["metric"])
    output = []
    for key, family in sorted(families.items()):
        if [f"{x['seed']}:{x['contrast']}" for x in family] != primary["tests"]:
            raise ValueError("incomplete_six_test_holm_family")
        holm(family)
        paired_stability = {
            contrast: seed_summary([next(row["mean_difference"] for row in family
                                          if row["seed"] == seed and row["contrast"] == contrast)
                                     for seed in SEEDS])
            for contrast in PROTOCOL["metrics"]["contrasts"]
        }
        arm_stability = {arm: seed_summary([
            next(row["by_arm"][arm]["mean"] for row in family if row["seed"] == seed) for seed in SEEDS
        ]) for arm in ARMS} if "by_arm" in family[0] else None
        output.append({"primary": key == primary_key, "tests": family,
                       "paired_stability": paired_stability, "arm_stability": arm_stability})
    if not any(family["primary"] for family in output):
        raise ValueError("missing_primary_holm_family")
    return {"score_rows_sha256": digest(rows), "inference_families": output, "endpoints": endpoints}
