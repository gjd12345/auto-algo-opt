"""Synthesize frozen quality-upgrade evaluation JSONs into zero-hardcoding thesis summaries.

Reads exclusively from raw locked evaluation JSONs and evolution logs under
``experiments/quality_upgrade/`` and writes four deterministic master summaries:
  1. cvrp_master_summary.json
  2. tsp_master_summary.json
  3. obp_master_summary.json
  4. cross_task_generalization_summary.json
"""

from __future__ import annotations

import json
import math
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
QDIR = REPO / "experiments" / "quality_upgrade"
SEEDS = (20261124, 20261125, 20261126)


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def _mean_sd(vals: list[float]) -> tuple[float, float]:
    if not vals:
        return 0.0, 0.0
    m = statistics.mean(vals)
    sd = statistics.stdev(vals) if len(vals) > 1 else 0.0
    return m, sd


def _load_racing_summary(task_dir: Path, method_prefix: str) -> dict[str, Any]:
    winners = []
    scorecards = []
    api_calls = []
    fallbacks = []
    for s in SEEDS:
        ev = _load(task_dir / "live" / f"{method_prefix}_s{s}" / "evolution.json")
        r = ev["racing"]
        winners.append(r["selected_mechanism"])
        scorecards.append(r["scorecard"])
        api_calls.append(int(r.get("api_calls", 0)))
        fallbacks.append(sum(int(v.get("format_fallbacks", 0)) for v in r["scorecard"].values()))
    # Average scorecard metrics across seeds
    avg_sc: dict[str, dict[str, float]] = {}
    for mech in scorecards[0]:
        avg_sc[mech] = {}
        for k, v in scorecards[0][mech].items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                avg_sc[mech][k] = round(statistics.mean(sc[mech][k] for sc in scorecards), 6)
    return {
        "selected_mechanisms_by_seed": winners,
        "unanimous_winner": winners[0] if len(set(winners)) == 1 else None,
        "total_api_calls": sum(api_calls),
        "total_format_fallbacks": sum(fallbacks),
        "mean_scorecard": avg_sc,
    }


def synthesize_cvrp() -> dict[str, Any]:
    final = _load(QDIR / "cvrp_final_eval.json")
    g2_500 = _load(QDIR / "cvrp_gate2_select64_t500.json")
    g2_1000 = _load(QDIR / "cvrp_gate2_select64_t1000.json")
    racing = _load_racing_summary(QDIR / "cvrp_live", "ours_bilevel_racing")

    suite_order = (
        "cvrp_ext_cvrplib_abp_74",
        "cvrp_ext_cvrplib_x_100",
        "cvrp_ext_eohs_256",
        "cvrp_final_accept_120",
    )
    suites_out: dict[str, Any] = {}
    for sid in suite_order:
        su = final["suites"][sid]
        ms = su["methods"]
        cw = ms["cw_ls"]["total_tour_length"]
        cs = ms["classic_sisr"]["total_tour_length"]

        baselines: dict[str, Any] = {}
        for bname in ("cw_ls", "cw_ls_raw", "classic_sisr", "manual_sisr"):
            if bname not in ms:
                continue
            r = ms[bname]
            tot = r["total_tour_length"]
            baselines[bname] = {
                "total_tour_length": tot,
                "reduction_vs_cw_ls_pct": 100.0 * (cw - tot) / cw,
                "gain_vs_classic_sisr_pct": 100.0 * (cs - tot) / cs,
                "mean_instance_gap_pct": r.get("mean_instance_gap_pct"),
                "weighted_gap_pct": r.get("weighted_gap_pct"),
                "exact_k_count": r.get("exact_k_count"),
                "exact_k_rate": r.get("exact_k_rate"),
                "paired_vs_cw_ls": r.get("paired_vs_cw_ls"),
                "paired_vs_classic_sisr": r.get("paired_vs_classic_sisr"),
            }

        evolved: dict[str, Any] = {}
        for mname in ("ours_math_sisr", "ours_bilevel_racing", "ours_no_math_sisr", "eoh_sisr", "eohs_sisr", "reevo_sisr"):
            per_seed = []
            for s in SEEDS:
                r = ms[f"{mname}_s{s}"]
                tot = r["total_tour_length"]
                p_cw = r.get("paired_vs_cw_ls") or {}
                p_cs = r.get("paired_vs_classic_sisr") or {}
                per_seed.append({
                    "seed": s,
                    "total_tour_length": tot,
                    "reduction_vs_cw_ls_pct": 100.0 * (cw - tot) / cw,
                    "gain_vs_classic_sisr_pct": 100.0 * (cs - tot) / cs,
                    "mean_instance_gap_pct": r.get("mean_instance_gap_pct"),
                    "weighted_gap_pct": r.get("weighted_gap_pct"),
                    "exact_k_count": r.get("exact_k_count"),
                    "exact_k_rate": r.get("exact_k_rate"),
                    "vs_cw_wtl": p_cw.get("wtl_candidate_vs_baseline"),
                    "vs_cw_ci95_pct": p_cw.get("rel_gain_ci95_pct"),
                    "vs_cw_p_holm": p_cw.get("p_holm_wilcoxon"),
                    "vs_cs_wtl": p_cs.get("wtl_candidate_vs_baseline"),
                    "vs_cs_ci95_pct": p_cs.get("rel_gain_ci95_pct"),
                    "vs_cs_p_wilcoxon": (p_cs.get("wilcoxon_signed_rank") or {}).get("p_two_sided"),
                    "vs_cs_p_holm": p_cs.get("p_holm_wilcoxon"),
                })
            tots = [x["total_tour_length"] for x in per_seed]
            mt, sdt = _mean_sd(tots)
            bks_eq = [x["mean_instance_gap_pct"] for x in per_seed if x["mean_instance_gap_pct"] is not None]
            bks_w = [x["weighted_gap_pct"] for x in per_seed if x["weighted_gap_pct"] is not None]
            eks = [x["exact_k_rate"] for x in per_seed if x["exact_k_rate"] is not None]
            evolved[mname] = {
                "mean_total_tour": mt,
                "sd_total_tour": sdt,
                "best_seed_total_tour": min(tots),
                "mean_reduction_vs_cw_ls_pct": 100.0 * (cw - mt) / cw,
                "mean_gain_vs_classic_sisr_pct": 100.0 * (cs - mt) / cs,
                "mean_bks_eq_gap_pct": statistics.mean(bks_eq) if bks_eq else None,
                "mean_bks_weighted_gap_pct": statistics.mean(bks_w) if bks_w else None,
                "mean_exact_k_rate": statistics.mean(eks) if eks else None,
                "meets_3pct_target": (100.0 * (cw - mt) / cw) >= 3.0,
                "per_seed": per_seed,
            }

        # Three-part attribution
        struct_gain = 100.0 * (cw - cs) / cw
        math_vs_nomath = 100.0 * (evolved["ours_no_math_sisr"]["mean_total_tour"] - evolved["ours_math_sisr"]["mean_total_tour"]) / evolved["ours_no_math_sisr"]["mean_total_tour"]
        bilevel_vs_nomath = 100.0 * (evolved["ours_no_math_sisr"]["mean_total_tour"] - evolved["ours_bilevel_racing"]["mean_total_tour"]) / evolved["ours_no_math_sisr"]["mean_total_tour"]
        suites_out[sid] = {
            "n_instances": su["n_instances"],
            "distance_convention": su["distance_convention"],
            "fleet_mode": su["fleet_mode"],
            "baselines": baselines,
            "evolved": evolved,
            "attribution": {
                "structure_upgrade_classic_sisr_vs_cw_ls_pct": struct_gain,
                "math_guided_vs_classic_sisr_pct": evolved["ours_math_sisr"]["mean_gain_vs_classic_sisr_pct"],
                "bilevel_racing_vs_classic_sisr_pct": evolved["ours_bilevel_racing"]["mean_gain_vs_classic_sisr_pct"],
                "math_guided_vs_no_math_pct": math_vs_nomath,
                "bilevel_racing_vs_no_math_pct": bilevel_vs_nomath,
            },
            "timing_appendix": su.get("timing_appendix"),
        }

    # Gate 2 summary (select_64 T=500 vs T=1000)
    gate2: dict[str, Any] = {}
    m5 = g2_500["suites"]["cvrp_select_multiscale_64"]["methods"]
    m10 = g2_1000["suites"]["cvrp_select_multiscale_64"]["methods"]
    for label in ("cw_ls", "classic_sisr", "manual_sisr", "ours_bilevel_racing", "ours_math_sisr", "ours_no_math_sisr", "eoh_sisr", "eohs_sisr", "reevo_sisr"):
        if label in m5:
            v5, v10 = m5[label]["total_tour_length"], m10[label]["total_tour_length"]
        else:
            v5 = statistics.mean(m5[f"{label}_s{s}"]["total_tour_length"] for s in SEEDS)
            v10 = statistics.mean(m10[f"{label}_s{s}"]["total_tour_length"] for s in SEEDS)
        gate2[label] = {
            "t500_total": v5,
            "t1000_total": v10,
            "marginal_gain_t500_to_t1000_pct": 100.0 * (v5 - v10) / v5,
        }

    return {
        "schema_version": "cvrp-master-summary/v1",
        "source_files": ["cvrp_final_eval.json", "cvrp_gate2_select64_t500.json", "cvrp_gate2_select64_t1000.json"],
        "work_budget_T": 500,
        "llm_budget_B": 100,
        "seeds": list(SEEDS),
        "outer_racing": racing,
        "gate2_select64": gate2,
        "suites": suites_out,
    }


def synthesize_tsp() -> dict[str, Any]:
    final = _load(QDIR / "tsp_final_eval.json")
    racing = _load_racing_summary(QDIR / "tsp_live", "ours_bilevel_racing_tsp")
    suite_order = ("tsp_ext_tsplib_euc2d", "tsp_ext_eohs_128", "tsp_quality_independent_72")
    suites_out: dict[str, Any] = {}

    for sid in suite_order:
        su = final["suites"][sid]
        sols = su["solvers"]
        nn = sols["tsp_nn_2opt"]["total_tour_length"]
        repo_best = sols["tsp_repo_best_knn"]["total_tour_length"]
        cg = sols["classic_gls_ils"]["total_tour_length"]

        baselines: dict[str, Any] = {}
        for bname in ("tsp_nn_2opt", "tsp_farthest_insertion_2opt", "tsp_repo_best_knn", "classic_gls_ils", "theorem_b_gls_ils"):
            r = sols[bname]
            tot = r["total_tour_length"]
            baselines[bname] = {
                "total_tour_length": tot,
                "reduction_vs_nn_2opt_pct": 100.0 * (nn - tot) / nn,
                "reduction_vs_repo_best_pct": 100.0 * (repo_best - tot) / repo_best,
                "gain_vs_classic_gls_pct": 100.0 * (cg - tot) / cg,
                "vs_nn_2opt": r.get("vs_nn_2opt"),
                "vs_classic_gls_ils": r.get("vs_classic_gls_ils"),
                "median_solve_ms": r.get("median_solve_ms"),
            }

        evolved: dict[str, Any] = {}
        for mname in ("eohs_tsp", "ours_math_tsp", "ours_no_math_tsp", "eoh_tsp", "ours_bilevel_racing_tsp", "reevo_tsp"):
            per_seed = []
            for s in SEEDS:
                r = sols[f"{mname}_s{s}"]
                tot = r["total_tour_length"]
                v_nn = r.get("vs_nn_2opt") or {}
                v_cg = r.get("vs_classic_gls_ils") or {}
                per_seed.append({
                    "seed": s,
                    "total_tour_length": tot,
                    "reduction_vs_nn_2opt_pct": 100.0 * (nn - tot) / nn,
                    "reduction_vs_repo_best_pct": 100.0 * (repo_best - tot) / repo_best,
                    "gain_vs_classic_gls_pct": 100.0 * (cg - tot) / cg,
                    "vs_nn_wtl": v_nn.get("wtl_candidate_vs_baseline"),
                    "vs_nn_ci95_pct": v_nn.get("rel_gain_ci95_pct"),
                    "vs_nn_p_holm": v_nn.get("p_holm_bonferroni") or v_nn.get("p_holm_wilcoxon"),
                    "vs_cg_wtl": v_cg.get("wtl_candidate_vs_baseline"),
                    "vs_cg_ci95_pct": v_cg.get("rel_gain_ci95_pct"),
                    "vs_cg_p_wilcoxon": (v_cg.get("wilcoxon_signed_rank") or {}).get("p_two_sided"),
                    "vs_cg_p_holm": v_cg.get("p_holm_bonferroni") or v_cg.get("p_holm_wilcoxon"),
                    "median_solve_ms": r.get("median_solve_ms"),
                })
            tots = [x["total_tour_length"] for x in per_seed]
            mt, sdt = _mean_sd(tots)
            evolved[mname] = {
                "mean_total_tour": mt,
                "sd_total_tour": sdt,
                "best_seed_total_tour": min(tots),
                "mean_reduction_vs_nn_2opt_pct": 100.0 * (nn - mt) / nn,
                "mean_reduction_vs_repo_best_pct": 100.0 * (repo_best - mt) / repo_best,
                "mean_gain_vs_classic_gls_pct": 100.0 * (cg - mt) / cg,
                "per_seed": per_seed,
            }

        suites_out[sid] = {
            "n_instances": su["instance_count"],
            "distance_convention": su["distance_convention"],
            "baselines": baselines,
            "evolved": evolved,
            "attribution": {
                "structure_upgrade_gls_vs_nn_2opt_pct": 100.0 * (nn - cg) / nn,
                "analytical_theorem_b_vs_classic_gls_pct": baselines["theorem_b_gls_ils"]["gain_vs_classic_gls_pct"],
                "ours_math_vs_classic_gls_pct": evolved["ours_math_tsp"]["mean_gain_vs_classic_gls_pct"],
                "eohs_portfolio_vs_classic_gls_pct": evolved["eohs_tsp"]["mean_gain_vs_classic_gls_pct"],
            },
        }

    return {
        "schema_version": "tsp-master-summary/v1",
        "source_files": ["tsp_final_eval.json"],
        "work_budget_T": 200,
        "llm_budget_B": 60,
        "seeds": list(SEEDS),
        "outer_racing": racing,
        "suites": suites_out,
    }


def synthesize_obp() -> dict[str, Any]:
    racing = _load_racing_summary(QDIR / "obp_live", "ours_bilevel_racing_obp")
    suites = ("obp_stream_independent_60", "obp_ext_eoh_weibull", "obp_ext_bpplib")
    spaces = ("anyfit", "open_aware")
    out: dict[str, Any] = {}

    for suite in suites:
        out[suite] = {}
        for space in spaces:
            d = _load(QDIR / f"obp_final_{suite}_{space}.json")
            baselines: dict[str, Any] = {}
            by_m: dict[str, list[dict[str, Any]]] = defaultdict(list)
            bf_bins = next(r["total_bins_used"] for r in d["summary"] if r["solver"] == "Best-Fit")
            for row in d["summary"]:
                name = row["solver"]
                if "_s202611" in name:
                    by_m[name.rsplit("_s", 1)[0]].append(row)
                else:
                    baselines[name] = {
                        "total_bins_used": row["total_bins_used"],
                        "excess_over_L1_pct": row["excess_over_L1_pct"],
                        "excess_over_L2_pct": row["excess_over_L2_pct"],
                        "rel_gain_vs_best_fit_pct": row["rel_gain_vs_baseline_pct"],
                        "rel_gain_ci95_pct": row["rel_gain_ci95_pct"],
                        "wtl_vs_best_fit": row["wtl_candidate_vs_baseline"],
                        "p_wilcoxon": row["wilcoxon_signed_rank"]["p_two_sided"],
                        "p_holm": row["p_holm_bonferroni"],
                        "scale_8x_exact_matches": row["scale_8x_exact_matches"],
                        "scale_8x_checked": row["scale_8x_checked"],
                        "median_solve_ms": row["median_solve_ms"],
                    }

            evolved: dict[str, Any] = {}
            for m, rows in sorted(by_m.items()):
                rows_sorted = sorted(rows, key=lambda r: int(r["solver"].rsplit("_s", 1)[1]))
                bins = [r["total_bins_used"] for r in rows_sorted]
                mb, sdb = _mean_sd([float(x) for x in bins])
                evolved[m] = {
                    "mean_total_bins": mb,
                    "sd_total_bins": sdb,
                    "best_seed_total_bins": min(bins),
                    "mean_excess_over_L2_pct": statistics.mean(r["excess_over_L2_pct"] for r in rows_sorted),
                    "mean_gain_vs_best_fit_pct": 100.0 * (bf_bins - mb) / bf_bins,
                    "scale_8x_exact_matches": sum(r["scale_8x_exact_matches"] for r in rows_sorted),
                    "scale_8x_checked": sum(r["scale_8x_checked"] for r in rows_sorted),
                    "per_seed": [
                        {
                            "seed": int(r["solver"].rsplit("_s", 1)[1]),
                            "total_bins_used": r["total_bins_used"],
                            "gain_vs_best_fit_pct": r["rel_gain_vs_baseline_pct"],
                            "ci95_pct": r["rel_gain_ci95_pct"],
                            "wtl_vs_best_fit": r["wtl_candidate_vs_baseline"],
                            "p_wilcoxon": r["wilcoxon_signed_rank"]["p_two_sided"],
                            "p_holm": r["p_holm_bonferroni"],
                        }
                        for r in rows_sorted
                    ],
                }

            # Per-regime breakdown for independent_60
            regimes_out = {}
            if suite == "obp_stream_independent_60":
                reg_solver: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
                for blk in d["instances"]:
                    sname = blk["solver"]
                    for r in blk["results"]:
                        reg = r.get("obp_regime") or r.get("regime") or r["instance_id"].split("_")[1]
                        reg_solver[reg][sname] += int(r["bins_used"])
                for reg, mp in sorted(reg_solver.items()):
                    rbf = mp["Best-Fit"]
                    reg_entry = {"Best-Fit": rbf}
                    for b in ("First-Fit", "Harmonic", "FunSearch", "EoH", "EoH-S", "ReEvo"):
                        if b in mp:
                            reg_entry[b] = mp[b]
                    for m in by_m:
                        vals = [mp[f"{m}_s{s}"] for s in SEEDS]
                        reg_entry[m] = {
                            "mean_bins": statistics.mean(vals),
                            "gain_vs_best_fit_pct": 100.0 * (rbf - statistics.mean(vals)) / rbf,
                            "seeds": vals,
                        }
                    regimes_out[reg] = reg_entry

            out[suite][space] = {
                "n_instances": len(d["instances"][0]["results"]),
                "baselines": baselines,
                "evolved": evolved,
                "per_regime": regimes_out if regimes_out else None,
            }

    return {
        "schema_version": "obp-master-summary/v1",
        "source_files": [f"obp_final_{s}_{sp}.json" for s in suites for sp in spaces],
        "llm_budget_B": 60,
        "seeds": list(SEEDS),
        "outer_racing": racing,
        "suites": out,
    }


def synthesize_cross_task(cvrp: dict[str, Any], tsp: dict[str, Any], obp: dict[str, Any]) -> dict[str, Any]:
    abp = cvrp["suites"]["cvrp_ext_cvrplib_abp_74"]
    setx = cvrp["suites"]["cvrp_ext_cvrplib_x_100"]
    ceohs = cvrp["suites"]["cvrp_ext_eohs_256"]
    blind = cvrp["suites"]["cvrp_final_accept_120"]

    tsplib = tsp["suites"]["tsp_ext_tsplib_euc2d"]
    teohs = tsp["suites"]["tsp_ext_eohs_128"]
    tind = tsp["suites"]["tsp_quality_independent_72"]

    oind_oa = obp["suites"]["obp_stream_independent_60"]["open_aware"]
    oind_af = obp["suites"]["obp_stream_independent_60"]["anyfit"]
    obpp_oa = obp["suites"]["obp_ext_bpplib"]["open_aware"]

    return {
        "schema_version": "cross-task-generalization-summary/v1",
        "shared_mechanisms": {
            "mechanism_B_zero_api_outer_racing": {
                "description": "Zero-API short-pilot outer mechanism racing selecting solving skeleton / action space before inner scoring-rule evolution",
                "api_calls_across_all_9_runs": (
                    cvrp["outer_racing"]["total_api_calls"]
                    + tsp["outer_racing"]["total_api_calls"]
                    + obp["outer_racing"]["total_api_calls"]
                ),
                "format_fallbacks_across_all_9_runs": (
                    cvrp["outer_racing"]["total_format_fallbacks"]
                    + tsp["outer_racing"]["total_format_fallbacks"]
                    + obp["outer_racing"]["total_format_fallbacks"]
                ),
                "cvrp": {
                    "selected": cvrp["outer_racing"]["unanimous_winner"],
                    "structure_gain_abp74_pct": abp["attribution"]["structure_upgrade_classic_sisr_vs_cw_ls_pct"],
                    "structure_gain_setx100_pct": setx["attribution"]["structure_upgrade_classic_sisr_vs_cw_ls_pct"],
                    "structure_gain_blind120_pct": blind["attribution"]["structure_upgrade_classic_sisr_vs_cw_ls_pct"],
                },
                "tsp": {
                    "selected": tsp["outer_racing"]["unanimous_winner"],
                    "structure_gain_tsplib18_pct": tsplib["attribution"]["structure_upgrade_gls_vs_nn_2opt_pct"],
                    "structure_gain_eohs128_pct": teohs["attribution"]["structure_upgrade_gls_vs_nn_2opt_pct"],
                    "structure_gain_ind72_pct": tind["attribution"]["structure_upgrade_gls_vs_nn_2opt_pct"],
                },
                "obp": {
                    "selected": obp["outer_racing"]["unanimous_winner"],
                    "bilevel_racing_ind60_gain_vs_bf_pct": oind_oa["evolved"]["ours_bilevel_racing_obp"]["mean_gain_vs_best_fit_pct"],
                    "bilevel_racing_bimodal_gain_pct": oind_oa["per_regime"]["bimodal_asymmetric"]["ours_bilevel_racing_obp"]["gain_vs_best_fit_pct"],
                    "bilevel_racing_triplet_gain_pct": oind_oa["per_regime"]["triplet_hard"]["ours_bilevel_racing_obp"]["gain_vs_best_fit_pct"],
                },
            },
            "mechanism_A_math_excess_and_feedback": {
                "description": "Dimensionless mathematical excess decomposition + reference-free diagnostic feedback + stagnation-triggered directed restart",
                "cvrp": {
                    "ours_math_vs_no_math_abp74_pct": abp["attribution"]["math_guided_vs_no_math_pct"],
                    "ours_math_vs_classic_sisr_abp74_pct": abp["attribution"]["math_guided_vs_classic_sisr_pct"],
                    "ours_math_vs_no_math_eohs256_pct": ceohs["attribution"]["math_guided_vs_no_math_pct"],
                    "ours_math_vs_classic_sisr_eohs256_pct": ceohs["attribution"]["math_guided_vs_classic_sisr_pct"],
                    "ours_bilevel_vs_no_math_setx100_pct": setx["attribution"]["bilevel_racing_vs_no_math_pct"],
                    "ours_bilevel_vs_no_math_blind120_pct": blind["attribution"]["bilevel_racing_vs_no_math_pct"],
                },
                "tsp": {
                    "analytical_theorem_b_vs_classic_gls_tsplib18_pct": tsplib["attribution"]["analytical_theorem_b_vs_classic_gls_pct"],
                    "analytical_theorem_b_vs_classic_gls_eohs128_pct": teohs["attribution"]["analytical_theorem_b_vs_classic_gls_pct"],
                    "analytical_theorem_b_vs_classic_gls_ind72_pct": tind["attribution"]["analytical_theorem_b_vs_classic_gls_pct"],
                    "ours_math_vs_classic_gls_eohs128_pct": teohs["attribution"]["ours_math_vs_classic_gls_pct"],
                    "ours_math_vs_no_math_eohs128_pct": 100.0 * (teohs["evolved"]["ours_no_math_tsp"]["mean_total_tour"] - teohs["evolved"]["ours_math_tsp"]["mean_total_tour"]) / teohs["evolved"]["ours_no_math_tsp"]["mean_total_tour"],
                    "ours_math_vs_classic_gls_ind72_pct": tind["attribution"]["ours_math_vs_classic_gls_pct"],
                },
                "obp": {
                    "open_aware_bilevel_vs_no_math_ind60_pct": oind_oa["evolved"]["ours_bilevel_racing_obp"]["mean_gain_vs_best_fit_pct"] - oind_oa["evolved"]["ours_no_math_obp_oa"]["mean_gain_vs_best_fit_pct"],
                    "open_aware_math_vs_no_math_ind60_pct": oind_oa["evolved"]["ours_math_obp_oa"]["mean_gain_vs_best_fit_pct"] - oind_oa["evolved"]["ours_no_math_obp_oa"]["mean_gain_vs_best_fit_pct"],
                    "anyfit_no_math_feature_gain_ind60_pct": oind_af["evolved"]["ours_no_math_obp_af"]["mean_gain_vs_best_fit_pct"],
                    "bpplib_8x_scale_invariance_ours": f"{obpp_oa['evolved']['ours_bilevel_racing_obp']['scale_8x_exact_matches']}/{obpp_oa['evolved']['ours_bilevel_racing_obp']['scale_8x_checked']}",
                    "bpplib_8x_scale_invariance_upstream_eohs": f"{obpp_oa['baselines']['EoH-S']['scale_8x_exact_matches']}/{obpp_oa['baselines']['EoH-S']['scale_8x_checked']}",
                },
            },
            "portfolio_budget_split_contrast": {
                "description": "Why equal-budget 3-rule portfolio (EoH-S) helps fast-saturating TSP GLS+ILS but hurts deep-chain CVRP SISR",
                "cvrp_eohs_vs_ours_bilevel_setx100_pct": 100.0 * (setx["evolved"]["ours_bilevel_racing"]["mean_total_tour"] - setx["evolved"]["eohs_sisr"]["mean_total_tour"]) / setx["evolved"]["ours_bilevel_racing"]["mean_total_tour"],
                "cvrp_eohs_vs_ours_math_abp74_pct": 100.0 * (abp["evolved"]["ours_math_sisr"]["mean_total_tour"] - abp["evolved"]["eohs_sisr"]["mean_total_tour"]) / abp["evolved"]["ours_math_sisr"]["mean_total_tour"],
                "tsp_eohs_vs_classic_gls_ind72_pct": tind["attribution"]["eohs_portfolio_vs_classic_gls_pct"],
                "tsp_eohs_vs_classic_gls_eohs128_pct": teohs["attribution"]["eohs_portfolio_vs_classic_gls_pct"],
            },
        },
    }


def main() -> int:
    cvrp = synthesize_cvrp()
    tsp = synthesize_tsp()
    obp = synthesize_obp()
    cross = synthesize_cross_task(cvrp, tsp, obp)

    _write(QDIR / "cvrp_master_summary.json", cvrp)
    _write(QDIR / "tsp_master_summary.json", tsp)
    _write(QDIR / "obp_master_summary.json", obp)
    _write(QDIR / "cross_task_generalization_summary.json", cross)
    print(json.dumps(cross, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
