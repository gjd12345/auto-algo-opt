"""Equal-evaluation-budget controlled comparison: Fixed Strong Structure vs Multi-Structure Joint Design.

Zero new paid LLM calls. Reuses archived inner rule pools from bilevel-v2-evidence under
identical evaluation budgets (24 dev evals x 4 cases -> top 6 select x 8 cases -> fresh unseen confirm),
charging every screening probe, rejected trial, and infeasible candidate strictly against the budget.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import re
from pathlib import Path
from time import perf_counter
from typing import Any

import numpy as np

from agent_skill_loop.interface_design import obp_v2 as obp
from agent_skill_loop.interface_design.tsp_v2 import (
    CLASSIC_TSP_V2_PROGRAM,
    THEOREM_B2_ANALYTICAL_PROGRAM,
)
from decision.data import valid
from paired import linux as plinux
from paired.protocol import ROOT, SEEDS, read, write

from .obp_paired import (
    NEUTRAL_OBP_PROGRAM,
    OBP_SLATE_BY_ID,
    THEOREM_C2_OA_PROGRAM,
    THEOREM_C3_OA_PROGRAM,
    build_obp_panel,
    evaluate_obp_linux,
)
from .run_confirm_and_public import apply_holm, balanced_tsp_confirm, paired_stats
from .run_fresh_confirmation import independent_cvrp_confirm
from .tsp_space import TspV2Config

V2_BASE = ROOT.parent / "bilevel-v2-evidence"
OUT_DIR = V2_BASE / "final_audit_v3" / "fixed_vs_joint"
HANDOFF_DATA = ROOT / "docs/bilevel-v2-handoff/data"


def _extract_py_block(raw: str) -> str:
    txt = raw
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict) and obj.get("choices"):
            txt = obj["choices"][0]["message"]["content"] or ""
    except Exception:
        pass
    chunks = re.findall(r"```(?:python|py)?\s*\n(.*?)```", txt, re.S | re.I)
    return (max(chunks, key=len) if chunks else txt).strip()


def _hash_obj(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode("utf-8")).hexdigest()


def _build_dev_select_cvrp() -> tuple[list, list]:
    """4 fast dev cases + 8 select cases from dedicated unseen seeds (disjoint from confirm 202612191)."""
    full_dev, _ = independent_cvrp_confirm(seed=202612171)
    # 4 dev cases: 2x150, 2x200 at 0.35s each
    dev = [(c[0], c[1], c[2], 0.35) for c in (full_dev[0], full_dev[5], full_dev[8], full_dev[13])]
    full_sel, _ = independent_cvrp_confirm(seed=202612172)
    # 8 select cases: 4x150, 4x200 at 0.45s each
    sel = [(c[0], c[1], c[2], 0.45) for c in (full_sel[0], full_sel[3], full_sel[5], full_sel[6], full_sel[8], full_sel[11], full_sel[13], full_sel[14])]
    return dev, sel


def _build_dev_select_tsp() -> tuple[list, list]:
    """4 fast dev cases + 8 select cases from dedicated unseen seeds (disjoint from confirm 202612192)."""
    full_dev = balanced_tsp_confirm(seed=202612173)
    dev = [(c[0], None, 0, 0.35) for c in (full_dev[0], full_dev[1], full_dev[2], full_dev[3])]
    full_sel = balanced_tsp_confirm(seed=202612174)
    sel = [(c[0], None, 0, 0.45) for c in full_sel[:8]]
    return dev, sel


def _collect_obp_rule_pool(limit: int = 24) -> list[str]:
    pool: list[str] = [THEOREM_C3_OA_PROGRAM, THEOREM_C2_OA_PROGRAM, NEUTRAL_OBP_PROGRAM]
    seen = {_hash_obj(p) for p in pool}
    for prefix in ("obp-bilevel_v3", "obp-bilevel_v2"):
        for sd in SEEDS:
            d = V2_BASE / f"{prefix}-{sd}"
            if not d.exists():
                continue
            for fp in sorted(d.glob("*-response.txt")):
                code = _extract_py_block(fp.read_text(encoding="utf-8", errors="replace"))
                if "def score_bins(" not in code:
                    continue
                h = _hash_obj(code)
                if h in seen:
                    continue
                try:
                    obp.compile_obp_v2_program(code, action_space=obp.GUARDED_OPEN_AWARE)
                except Exception:
                    continue
                seen.add(h)
                pool.append(code)
                if len(pool) >= limit:
                    return pool
    return pool[:limit]


def _collect_tsp_rule_pool(limit: int = 24) -> list[str]:
    pool: list[str] = [THEOREM_B2_ANALYTICAL_PROGRAM, CLASSIC_TSP_V2_PROGRAM]
    seen = {_hash_obj(p) for p in pool}
    for sd in SEEDS:
        d = V2_BASE / f"tsp-bilevel-v2-{sd}"
        for fp in sorted(d.glob("*-response.txt")):
            code = _extract_py_block(fp.read_text(encoding="utf-8", errors="replace"))
            if "def score_penalize_edges(" not in code:
                continue
            h = _hash_obj(code)
            if h in seen:
                continue
            seen.add(h)
            pool.append(code)
            if len(pool) >= limit:
                return pool
    return pool[:limit]


def _collect_cvrp_rule_pool(limit: int = 24) -> list[dict[str, Any]]:
    pool: list[dict[str, Any]] = [
        {"ruin_weights": None, "recreate_weights": None, "early_rounds": 8, "stag_period": 18, "stag_burst": 5},
    ]
    seen = {_hash_obj(p) for p in pool}
    for sd in SEEDS:
        d = V2_BASE / f"cvrp-bilevel-v2-{sd}"
        for fp in sorted(d.glob("*-inner.json")):
            obj = read(fp)
            spec = obj.get("entry", {}).get("spec", {})
            rule = {
                "ruin_weights": spec.get("ruin_weights"),
                "recreate_weights": spec.get("recreate_weights"),
                "early_rounds": spec.get("early_rounds", 8),
                "stag_period": spec.get("stag_period", 18),
                "stag_burst": spec.get("stag_burst", 5),
            }
            h = _hash_obj(rule)
            if h in seen:
                continue
            seen.add(h)
            pool.append(rule)
            if len(pool) >= limit:
                return pool
    return pool[:limit]


def _run_equal_budget_protocol(
    task: str,
    structures: dict[str, Any],
    classic_struct_name: str,
    oracle_struct_name: str,
    rules: list[Any],
    eval_fn,
    eval_confirm_fn,
) -> dict[str, Any]:
    """Run strictly matched 24-dev -> 6-select -> fresh-confirm comparison for 3 arms:
    1) fixed_classic_structure: 24 dev evals on classic_struct_name
    2) fixed_oracle_strong_structure: 24 dev evals on oracle_struct_name
    3) multi_structure_joint: 4 screening + 2x6 halving + 1x8 focus = 24 dev evals across all 4 structures
    """
    assert len(structures) == 4
    assert len(rules) >= 24

    memo_dev: dict[tuple[str, int], float] = {}
    memo_sel: dict[tuple[str, int], float] = {}

    def eval_dev(sname: str, ridx: int) -> float:
        key = (sname, ridx)
        if key not in memo_dev:
            memo_dev[key] = float(eval_fn("dev", structures[sname], rules[ridx]))
        return memo_dev[key]

    def eval_sel(sname: str, ridx: int) -> float:
        key = (sname, ridx)
        if key not in memo_sel:
            memo_sel[key] = float(eval_fn("select", structures[sname], rules[ridx]))
        return memo_sel[key]

    def select_winner(cands: list[tuple[str, int, float]]) -> tuple[str, int, float]:
        # Take top-6 distinct candidates by dev score, evaluate on select panel, pick best
        ordered = sorted(cands, key=lambda x: x[2])[:6]
        best = None
        for sname, ridx, _dscore in ordered:
            sscore = eval_sel(sname, ridx)
            if best is None or sscore < best[2]:
                best = (sname, ridx, sscore)
        assert best is not None
        return best

    # Arm 1: Fixed Classic Structure (24 dev evals)
    fixed_classic_cands = [(classic_struct_name, i, eval_dev(classic_struct_name, i)) for i in range(24)]
    win_fc = select_winner(fixed_classic_cands)

    # Arm 2: Fixed Oracle Strong Structure (24 dev evals)
    fixed_oracle_cands = [(oracle_struct_name, i, eval_dev(oracle_struct_name, i)) for i in range(24)]
    win_fo = select_winner(fixed_oracle_cands)

    # Arm 3: Multi-Structure Joint (4 screen + 2x6 halving + 1x8 focus = 24 dev evals strictly!)
    joint_cands: list[tuple[str, int, float]] = []
    # Stage 1: Screen all 4 structures with rule 0 (4 evals)
    screen_scores = []
    for sname in structures:
        sc = eval_dev(sname, 0)
        joint_cands.append((sname, 0, sc))
        screen_scores.append((sc, sname))
    screen_scores.sort(key=lambda x: x[0])
    top2 = [screen_scores[0][1], screen_scores[1][1]]

    # Stage 2: Successive Halving on top 2 structures, 6 rules each (rules 1..6 -> 12 evals, total 16)
    top2_best = []
    for sname in top2:
        best_s = min(sc for sc, sn in screen_scores if sn == sname)
        for ridx in range(1, 7):
            sc = eval_dev(sname, ridx)
            joint_cands.append((sname, ridx, sc))
            if sc < best_s:
                best_s = sc
        top2_best.append((best_s, sname))
    top2_best.sort(key=lambda x: x[0])
    winner_struct = top2_best[0][1]

    # Stage 3: Focus remaining 8 evals on winner_struct (rules 7..14 -> 8 evals, total strictly 24!)
    for ridx in range(7, 15):
        sc = eval_dev(winner_struct, ridx)
        joint_cands.append((winner_struct, ridx, sc))
    assert len(joint_cands) == 24
    win_jt = select_winner(joint_cands)

    # Final evaluation on fresh unseen confirmation panel
    confirm_costs = {
        "fixed_classic": eval_confirm_fn("fixed_classic", structures[win_fc[0]], rules[win_fc[1]]),
        "fixed_oracle_strong": eval_confirm_fn("fixed_oracle_strong", structures[win_fo[0]], rules[win_fo[1]]),
        "multi_structure_joint": eval_confirm_fn("multi_structure_joint", structures[win_jt[0]], rules[win_jt[1]]),
    }

    st_vs_classic = paired_stats(confirm_costs["multi_structure_joint"], confirm_costs["fixed_classic"])
    st_vs_oracle = paired_stats(confirm_costs["multi_structure_joint"], confirm_costs["fixed_oracle_strong"])

    print(
        f"[FIXED-VS-JOINT:{task.upper()}] joint_struct={win_jt[0]} (rule#{win_jt[1]}) | "
        f"vs_fixed_classic: eq={st_vs_classic['eq_pct']:+.4f}% W/T/L={st_vs_classic['w_t_l']} CI=[{st_vs_classic['ci_lo']},{st_vs_classic['ci_hi']}] p={st_vs_classic['p_wilcoxon']:.5g} | "
        f"vs_fixed_oracle: eq={st_vs_oracle['eq_pct']:+.4f}% W/T/L={st_vs_oracle['w_t_l']} CI=[{st_vs_oracle['ci_lo']},{st_vs_oracle['ci_hi']}] p={st_vs_oracle['p_wilcoxon']:.5g}",
        flush=True,
    )
    return {
        "task": task,
        "dev_budget_evals": 24,
        "select_budget_evals": 6,
        "fixed_classic_winner": {"structure": win_fc[0], "rule_idx": win_fc[1], "select_score": round(win_fc[2], 6)},
        "fixed_oracle_winner": {"structure": win_fo[0], "rule_idx": win_fo[1], "select_score": round(win_fo[2], 6)},
        "joint_winner": {"structure": win_jt[0], "rule_idx": win_jt[1], "select_score": round(win_jt[2], 6), "top2_after_screen": top2},
        "joint_vs_fixed_classic": st_vs_classic,
        "joint_vs_fixed_oracle": st_vs_oracle,
        "confirm_costs": confirm_costs,
    }


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    HANDOFF_DATA.mkdir(parents=True, exist_ok=True)
    plinux.BASE = V2_BASE
    plinux.stage()

    lock = read(V2_BASE / "final_audit_v3" / "final_release_lock.json")
    results = {}

    # ---------------- 1. OBP ----------------
    obp_cache = OUT_DIR / "obp_result.json"
    if obp_cache.exists():
        results["obp"] = read(obp_cache)
    else:
        obp_rules = _collect_obp_rule_pool(24)
        obp_structs = {
            "anyfit__none": OBP_SLATE_BY_ID["obp__anyfit__none"],
            "anyfit__tight": OBP_SLATE_BY_ID["obp__anyfit__tight"],
            "open_aware__none": OBP_SLATE_BY_ID["obp__open_aware__none"],
            "open_aware__tight": OBP_SLATE_BY_ID["obp__open_aware__tight"],
        }
        obp_dev = build_obp_panel("dev", seed_base=61000)[:4]
        obp_sel = build_obp_panel("select", seed_base=62000)[:8]
        obp_conf = build_obp_panel("confirm", seed_base=int(lock["fresh_confirm_seeds"]["obp_confirm_32"]))

        def _obp_eval(stage: str, cfg: dict, prog: str) -> float:
            streams = obp_dev if stage == "dev" else obp_sel
            ev = evaluate_obp_linux("bilevel", streams, config=cfg, program=prog)
            if not all(r.get("valid") for r in ev):
                return 10.0
            return float(np.mean([r["bins_used"] / s["bf_bins"] for r, s in zip(ev, streams)]))

        def _obp_confirm(_arm: str, cfg: dict, prog: str) -> list[int | None]:
            ev = evaluate_obp_linux("bilevel", obp_conf, config=cfg, program=prog)
            return [r["bins_used"] if r.get("valid") else None for r in ev]

        results["obp"] = _run_equal_budget_protocol(
            "obp", obp_structs, "anyfit__tight", "open_aware__tight", obp_rules, _obp_eval, _obp_confirm
        )
        write(obp_cache, results["obp"])

    # ---------------- 2. TSP ----------------
    tsp_cache = OUT_DIR / "tsp_result.json"
    if tsp_cache.exists():
        results["tsp"] = read(tsp_cache)
    else:
        tsp_rules = _collect_tsp_rule_pool(24)
        tsp_structs = {
            "gls_alpha_classic": TspV2Config({"init": "single_start", "candidate_graph": "alpha_1tree", "local_search": "two_three_or_opt", "paradigm": "gls", "perturbation": "standard_kick"}).to_dict(),
            "ils_geo_std": TspV2Config({"init": "multi_start_diverse", "candidate_graph": "geometric_knn", "local_search": "two_or_opt", "paradigm": "ils", "perturbation": "standard_kick"}).to_dict(),
            "ils_alpha_std": TspV2Config({"init": "multi_start_diverse", "candidate_graph": "alpha_1tree", "local_search": "two_or_opt", "paradigm": "ils", "perturbation": "standard_kick"}).to_dict(),
            "ils_alpha_guided": TspV2Config({"init": "multi_start_diverse", "candidate_graph": "alpha_1tree", "local_search": "two_or_opt", "paradigm": "ils", "perturbation": "guided_kick"}).to_dict(),
        }
        tsp_dev, tsp_sel = _build_dev_select_tsp()
        tsp_conf = balanced_tsp_confirm(int(lock["fresh_confirm_seeds"]["tsp_independent_24"]))
        tsp_dev_base = valid(tsp_dev, plinux.evaluate("tsp", {}, tsp_dev, seed=141))
        tsp_sel_base = valid(tsp_sel, plinux.evaluate("tsp", {}, tsp_sel, seed=141))

        def _tsp_eval(stage: str, cfg: dict, prog: str) -> float:
            pan = tsp_dev if stage == "dev" else tsp_sel
            base = tsp_dev_base if stage == "dev" else tsp_sel_base
            entry = {"engine": "bilevel_v2", "config": cfg, "program": prog}
            costs = valid(pan, plinux.evaluate("tsp", entry, pan, seed=141))
            if not all(c is not None for c in costs):
                return 10.0
            return float(np.mean([c / b for c, b in zip(costs, base)]))

        def _tsp_confirm(_arm: str, cfg: dict, prog: str) -> list[float | None]:
            entry = {"engine": "bilevel_v2", "config": cfg, "program": prog}
            return valid(tsp_conf, plinux.evaluate("tsp", entry, tsp_conf, seed=141))

        results["tsp"] = _run_equal_budget_protocol(
            "tsp", tsp_structs, "gls_alpha_classic", "ils_alpha_guided", tsp_rules, _tsp_eval, _tsp_confirm
        )
        write(tsp_cache, results["tsp"])

    # ---------------- 3. CVRP ----------------
    cvrp_cache = OUT_DIR / "cvrp_result.json"
    if cvrp_cache.exists():
        results["cvrp"] = read(cvrp_cache)
    else:
        cvrp_rules = _collect_cvrp_rule_pool(24)
        cvrp_structs = {
            "always_pulse_nolong": {"mode": "always", "pulse": True, "use_finish": True, "long_route_adapt": False, "long_route_degree": 12},
            "always_nopulse_long16": {"mode": "always", "pulse": False, "use_finish": True, "long_route_adapt": True, "long_route_degree": 16},
            "always_pulse_long16": {"mode": "always", "pulse": True, "use_finish": True, "long_route_adapt": True, "long_route_degree": 16},
            "adaptive_nopulse_long16": {"mode": "adaptive", "pulse": False, "use_finish": True, "long_route_adapt": True, "long_route_degree": 16},
        }
        cvrp_dev, cvrp_sel = _build_dev_select_cvrp()
        cvrp_conf, _ = independent_cvrp_confirm(int(lock["fresh_confirm_seeds"]["cvrp_independent_32"]))
        cvrp_dev_base = valid(cvrp_dev, plinux.evaluate("cvrp", {}, cvrp_dev, seed=141))
        cvrp_sel_base = valid(cvrp_sel, plinux.evaluate("cvrp", {}, cvrp_sel, seed=141))

        def _cvrp_entry(struct: dict, rule: dict) -> dict:
            sp = dict(struct)
            if rule.get("ruin_weights") is not None:
                sp["ruin_weights"] = rule["ruin_weights"]
            if rule.get("recreate_weights") is not None:
                sp["recreate_weights"] = rule["recreate_weights"]
            sp["early_rounds"] = rule.get("early_rounds", 8)
            sp["stag_period"] = rule.get("stag_period", 18)
            sp["stag_burst"] = rule.get("stag_burst", 5)
            return {"engine": "bilevel_v2", "spec": sp}

        def _cvrp_eval(stage: str, struct: dict, rule: dict) -> float:
            pan = cvrp_dev if stage == "dev" else cvrp_sel
            base = cvrp_dev_base if stage == "dev" else cvrp_sel_base
            costs = valid(pan, plinux.evaluate("cvrp", _cvrp_entry(struct, rule), pan, seed=141))
            if not all(c is not None for c in costs):
                return 10.0
            return float(np.mean([c / b for c, b in zip(costs, base)]))

        def _cvrp_confirm(_arm: str, struct: dict, rule: dict) -> list[float | None]:
            return valid(cvrp_conf, plinux.evaluate("cvrp", _cvrp_entry(struct, rule), cvrp_conf, seed=141))

        results["cvrp"] = _run_equal_budget_protocol(
            "cvrp", cvrp_structs, "always_pulse_nolong", "adaptive_nopulse_long16", cvrp_rules, _cvrp_eval, _cvrp_confirm
        )
        write(cvrp_cache, results["cvrp"])

    # Export CSV & JSON
    csv_rows = []
    for task in ("cvrp", "tsp", "obp"):
        r = results[task]
        for cmp_key, label in (("joint_vs_fixed_classic", "vs_fixed_classic_structure"), ("joint_vs_fixed_oracle", "vs_fixed_oracle_strong_structure")):
            st = r[cmp_key]
            csv_rows.append({
                "task": task,
                "comparison": label,
                "dev_budget_evals": r["dev_budget_evals"],
                "select_budget_evals": r["select_budget_evals"],
                "joint_selected_structure": r["joint_winner"]["structure"],
                "joint_rule_idx": r["joint_winner"]["rule_idx"],
                "ref_structure": r["fixed_classic_winner"]["structure"] if "classic" in label else r["fixed_oracle_winner"]["structure"],
                "n_confirm": st["n"],
                "eq_pct": st["eq_pct"],
                "tot_pct": st["tot_pct"],
                "w_t_l": st["w_t_l"],
                "ci_lo": st["ci_lo"],
                "ci_hi": st["ci_hi"],
                "p_wilcoxon": st["p_wilcoxon"],
            })
    apply_holm(csv_rows)
    with (HANDOFF_DATA / "fixed_vs_joint_comparison.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "task", "comparison", "dev_budget_evals", "select_budget_evals",
                "joint_selected_structure", "joint_rule_idx", "ref_structure",
                "n_confirm", "eq_pct", "tot_pct", "w_t_l", "ci_lo", "ci_hi", "p_wilcoxon", "p_holm",
            ],
        )
        w.writeheader()
        w.writerows(csv_rows)
    write(HANDOFF_DATA / "fixed_vs_joint_comparison.json", {"protocol": "24_dev_x_4_to_6_select_x_8_to_fresh_confirm", "results": results, "table": csv_rows})
    write(OUT_DIR / "fixed_vs_joint_full.json", results)
    print("[FIXED-VS-JOINT] ALL 3 TASKS COMPLETED.", flush=True)


if __name__ == "__main__":
    main()
