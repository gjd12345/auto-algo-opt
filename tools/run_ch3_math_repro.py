"""Reproducible offline verification for Thesis Chapter 3 mathematical claims.

Computes:
1. Layered radial integral lower bound R_layer(I) vs classic R(I) across all 430
   public CVRP benchmark instances (EoH-S 256, CVRPLIB Set A/B/P 74, Set X 100)
   under both strict metric `euc_2d_float` and descriptive `euc_2d_nint`, plus
   depot-involved triangle-inequality violation counts and the real X-n1001-k43
   rounding counterexample.
2. Non-metric graph shortest-path bound R_layer^sp(I) and nint rounding-error
   corrected bounds R_layer^rc(I; K) & R_layer^rc,free(I) on the 174 CVRPLIB
   euc_2d_nint instances (Set A/B/P 74 + Set X 100), checked against both
   reported and recomputed nint reference costs.
3. Controlled radial-asymmetry weight mu ablation (mu in {-0.15, 0.00, 0.15, 0.40},
   lambda=1.0, beta=0.0) across all 430 instances under both `postprocess_mode="none"`
   and `postprocess_mode="relocate_2opt"`, including paired 10k-bootstrap CIs for
   interaction contrast Gamma(+0.40).
"""

from __future__ import annotations

import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any

import numpy as np

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from agent_skill_loop.interface_design.math_closed_loop import cvrp_radial_bounds
from agent_skill_loop.interface_design.planner import build_interface_design
from agent_skill_loop.interface_design.runtime import evaluate_hook_on_instance_inprocess
from tools.run_external_baselines_2026 import _load_external


def _dist_matrix(coords: list[list[float]], conv: str) -> np.ndarray:
    arr = np.asarray(coords, dtype=np.float64)
    diff = arr[:, None, :] - arr[None, :, :]
    dmat = np.hypot(diff[..., 0], diff[..., 1])
    if conv == "euc_2d_nint":
        dmat = np.floor(dmat + 0.5)
    return dmat


def _triangle_violation_stats(instances: list[dict[str, Any]], conv: str) -> dict[str, Any]:
    viol_instances = 0
    x1001_example = None
    for inst in instances:
        coords = [inst["depot"]] + inst["customer_coordinates"]
        dmat = _dist_matrix(coords, conv)
        # Depot-involved triangle check: d(0, k) > d(0, j) + d(j, k)
        d0 = dmat[0, 1:]
        rhs = np.min(d0[:, None] + dmat[1:, 1:], axis=0)
        has_viol = bool(np.any(d0 > rhs + 1e-12))
        if has_viol:
            viol_instances += 1
        if inst["instance_id"] == "X-n1001-k43" and conv == "euc_2d_nint":
            n = len(d0)
            for j in range(1, n + 1):
                for k in range(1, n + 1):
                    if j == k:
                        continue
                    q_pair = inst["demands"][j - 1] + inst["demands"][k - 1]
                    if q_pair <= inst["capacity"] and dmat[0, k] > dmat[0, j] + dmat[j, k]:
                        tour_len = float(dmat[0, j] + dmat[j, k] + dmat[k, 0])
                        r_lb = 2.0 * float(dmat[0, k])
                        if tour_len < r_lb:
                            x1001_example = {
                                "instance_id": inst["instance_id"],
                                "j_0based": j - 1,
                                "k_0based": k - 1,
                                "d_0j": float(dmat[0, j]),
                                "d_jk": float(dmat[j, k]),
                                "d_0k": float(dmat[0, k]),
                                "two_customer_route_length": tour_len,
                                "two_customer_r_layer": r_lb,
                            }
                            break
                if x1001_example is not None:
                    break
    return {
        "depot_triangle_violation_instances": viol_instances,
        "total_instances": len(instances),
        "x1001_two_customer_counterexample": x1001_example,
    }


def compute_radial_bounds_summary(suites: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for suite in suites:
        sid = suite["suite_id"]
        insts = suite["instances"]
        native_conv = suite.get("distance_convention", "euc_2d_float")
        convs = ["euc_2d_float"] if native_conv == "euc_2d_float" else ["euc_2d_float", "euc_2d_nint"]
        suite_res: dict[str, Any] = {}
        for conv in convs:
            r_vals, rl_vals, r_pcts, rl_pcts, tightens = [], [], [], [], []
            viols_vs_ref = 0
            strict_count = 0
            x219 = None
            for inst in insts:
                r_val, rl_val = cvrp_radial_bounds(inst, conv)
                ref = float(inst["reference_objective"])
                r_vals.append(r_val)
                rl_vals.append(rl_val)
                r_pcts.append(100.0 * r_val / ref)
                rl_pcts.append(100.0 * rl_val / ref)
                tightens.append(100.0 * (rl_val - r_val) / r_val)
                if rl_val > r_val + 1e-12:
                    strict_count += 1
                if rl_val > ref + 1e-9:
                    viols_vs_ref += 1
                if inst["instance_id"] == "X-n219-k73":
                    x219 = {
                        "R": round(r_val, 4),
                        "R_layer": round(rl_val, 4),
                        "reference_objective": ref,
                        "gap_pct_below_ref": round(100.0 * (ref - rl_val) / ref, 4),
                    }
            suite_res[conv] = {
                "instance_count": len(insts),
                "violations_vs_ref": viols_vs_ref,
                "strictly_tighter_count": strict_count,
                "classic_R_pct_of_ref_mean": round(statistics.fmean(r_pcts), 4),
                "classic_R_mean": round(statistics.fmean(r_vals), 4),
                "layered_R_pct_of_ref_mean": round(statistics.fmean(rl_pcts), 4),
                "layered_R_mean": round(statistics.fmean(rl_vals), 4),
                "median_relative_tightening_pct": round(statistics.median(tightens), 4),
                "triangle_check": _triangle_violation_stats(insts, conv),
                "x_n219_k73": x219,
            }
        out[sid] = suite_res
    return out


def _dense_dijkstra_from_depot(dmat: np.ndarray) -> np.ndarray:
    """Exact O(n^2) single-source shortest paths from depot 0 on complete non-negative graph."""
    m = dmat.shape[0]
    dist = np.full(m, np.inf, dtype=np.float64)
    dist[0] = 0.0
    visited = np.zeros(m, dtype=bool)
    for _ in range(m):
        masked = np.where(visited, np.inf, dist)
        u = int(np.argmin(masked))
        if not np.isfinite(dist[u]):
            break
        visited[u] = True
        cand = dist[u] + dmat[u]
        dist = np.minimum(dist, cand)
    return dist


def _layered_bound_from_radii(radii: np.ndarray, demands: list[float], capacity: float) -> tuple[float, float]:
    """Compute (R_classic, R_layer) given per-customer non-negative radial distances."""
    n = len(radii)
    r_classic = 2.0 * float(sum(float(demands[i]) * float(radii[i]) for i in range(n))) / float(capacity)
    pairs = sorted((float(radii[i]), float(demands[i])) for i in range(n))
    rem_dem = sum(q for _, q in pairs)
    r_prev = 0.0
    r_layer = 0.0
    for r_cur, q_cur in pairs:
        if r_cur > r_prev:
            r_layer += 2.0 * math.ceil((rem_dem - 1e-12) / float(capacity)) * (r_cur - r_prev)
            r_prev = r_cur
        rem_dem -= q_cur
    return r_classic, r_layer


def compute_nonmetric_bounds_174(suites: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify Corollaries for R_layer^sp(I) and nint rounding corrections on 174 CVRPLIB instances."""
    out: dict[str, Any] = {}
    for suite in suites:
        if suite.get("distance_convention") != "euc_2d_nint":
            continue
        sid = suite["suite_id"]
        insts = suite["instances"]
        v_sp_rec = v_sp_rep = gt_rsp = 0
        v_rc_k_rec = v_rc_k_rep = 0
        v_rc_free_rec = v_rc_free_rep = 0
        med_sp, med_rck, med_rcfree = [], [], []
        for inst in insts:
            n = len(inst["customer_coordinates"])
            coords = [inst["depot"]] + inst["customer_coordinates"]
            dmat = _dist_matrix(coords, "euc_2d_nint")
            sp_dist = _dense_dijkstra_from_depot(dmat)[1:]
            r_sp, rl_sp = _layered_bound_from_radii(sp_dist, inst["demands"], float(inst["capacity"]))
            _, rl_float = cvrp_radial_bounds(inst, "euc_2d_float")
            k_route = int(inst.get("bks_routes_count") or inst["k_vehicles"])
            rl_rck = rl_float - 0.5 * (n + k_route)
            rl_rcfree = rl_float - float(n)

            rec_cost = float(inst["reference_objective"])
            rep_cost = float(inst.get("bks_recomputed_nint_cost") or rec_cost)
            if rl_sp > r_sp + 1e-12:
                gt_rsp += 1
            if rl_sp > rec_cost + 1e-9:
                v_sp_rec += 1
            if rl_sp > rep_cost + 1e-9:
                v_sp_rep += 1
            if rl_rck > rec_cost + 1e-9:
                v_rc_k_rec += 1
            if rl_rck > rep_cost + 1e-9:
                v_rc_k_rep += 1
            if rl_rcfree > rec_cost + 1e-9:
                v_rc_free_rec += 1
            if rl_rcfree > rep_cost + 1e-9:
                v_rc_free_rep += 1

            med_sp.append(100.0 * rl_sp / rec_cost)
            med_rck.append(100.0 * rl_rck / rec_cost)
            med_rcfree.append(100.0 * rl_rcfree / rec_cost)

        out[sid] = {
            "instance_count": len(insts),
            "r_layer_sp": {
                "violations_vs_recommended": v_sp_rec,
                "violations_vs_recomputed": v_sp_rep,
                "strictly_gt_R_sp": gt_rsp,
                "median_pct_of_ref": round(statistics.median(med_sp), 4),
            },
            "r_layer_rc_k": {
                "violations_vs_recommended": v_rc_k_rec,
                "violations_vs_recomputed": v_rc_k_rep,
                "median_pct_of_ref": round(statistics.median(med_rck), 4),
            },
            "r_layer_rc_free": {
                "violations_vs_recommended": v_rc_free_rec,
                "violations_vs_recomputed": v_rc_free_rep,
                "median_pct_of_ref": round(statistics.median(med_rcfree), 4),
            },
        }
    return out


def _paired_bootstrap_stats(deltas: list[float], refs: list[float], raw_diffs: list[float], seed: int = 20261124, n_boot: int = 10000) -> dict[str, Any]:
    arr = np.asarray(deltas, dtype=np.float64)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(arr), size=(n_boot, len(arr)))
    boot_means = arr[idx].mean(axis=1)
    lo, hi = np.percentile(boot_means, [2.5, 97.5])
    p_two = float(2.0 * min(np.mean(boot_means <= 0.0), np.mean(boot_means >= 0.0)))
    tot_diff = 100.0 * float(sum(raw_diffs)) / float(sum(refs))
    return {
        "mean_pp": round(float(arr.mean()), 4),
        "ci95_pp": [round(float(lo), 4), round(float(hi), 4)],
        "p_boot_two_sided": round(min(1.0, p_two), 6),
        "total_ref_weighted_pp": round(tot_diff, 4),
    }


def compute_mu_ablation(suites: list[dict[str, Any]]) -> dict[str, Any]:
    mus = (-0.15, 0.0, 0.15, 0.40)
    out: dict[str, Any] = {}
    d_raw = build_interface_design("cvrp_parallel_merge_static", postprocess_mode="none")
    for suite in suites:
        sid = suite["suite_id"]
        conv = suite.get("distance_convention", "euc_2d_float")
        insts = suite["instances"]
        suite_rows: list[dict[str, Any]] = []
        per_mu_post_gain: dict[float, list[float]] = {}
        per_mu_raw_gain_len: dict[float, list[float]] = {}
        refs_list = [float(inst["reference_objective"]) for inst in insts]
        for mu in mus:
            def score_merge_static(distance_matrix, demands, capacity, i_idx, j_idx, _mu=mu):
                dbar = max(float(np.mean(distance_matrix[0, 1:])), 1e-12)
                d0i = distance_matrix[0, i_idx]
                d0j = distance_matrix[0, j_idx]
                dij = distance_matrix[i_idx, j_idx]
                return (d0i + d0j - dij + _mu * np.abs(d0i - d0j)) / dbar

            raw_gaps, post_gaps, stem_pcts, raw_ks, post_ks = [], [], [], [], []
            post_gain_pcts, post_gain_lens = [], []
            for inst in insts:
                ref = float(inst["reference_objective"])
                res_raw = evaluate_hook_on_instance_inprocess(
                    template_id=d_raw.template_id,
                    template_version=d_raw.template_version,
                    hook_fn=score_merge_static,
                    instance=inst,
                    postprocess_mode="none",
                    template_options=dict(d_raw.template_options),
                    distance_convention=conv,
                    vehicle_limit_policy="free_fleet_min_k_lb",
                    solve_deadline_ms=None,
                )
                res_post = evaluate_hook_on_instance_inprocess(
                    template_id=d_raw.template_id,
                    template_version=d_raw.template_version,
                    hook_fn=score_merge_static,
                    instance=inst,
                    postprocess_mode="relocate_2opt",
                    template_options=dict(d_raw.template_options),
                    distance_convention=conv,
                    vehicle_limit_policy="free_fleet_min_k_lb",
                    solve_deadline_ms=None,
                )
                if not (res_raw["valid"] and res_post["valid"]):
                    raise RuntimeError(f"invalid_eval:{sid}:{inst['instance_id']}:{mu}")
                raw_len = float(res_raw.get("tour_length", res_raw["objective"]))
                post_len = float(res_post.get("tour_length", res_post["objective"]))
                coords = [inst["depot"]] + inst["customer_coordinates"]
                dmat = _dist_matrix(coords, conv)
                stem_len = 0.0
                for route in res_raw["routes"]:
                    inner = [node for node in route if node != 0]
                    if inner:
                        stem_len += float(dmat[0, inner[0]] + dmat[inner[-1], 0])
                raw_gaps.append(100.0 * (raw_len - ref) / ref)
                post_gaps.append(100.0 * (post_len - ref) / ref)
                post_gain_pcts.append(100.0 * (raw_len - post_len) / ref)
                post_gain_lens.append(raw_len - post_len)
                stem_pcts.append(100.0 * stem_len / raw_len)
                raw_ks.append(int(res_raw["route_count"]))
                post_ks.append(int(res_post["route_count"]))
            per_mu_post_gain[mu] = post_gain_pcts
            per_mu_raw_gain_len[mu] = post_gain_lens
            suite_rows.append(
                {
                    "mu": mu,
                    "raw_gap_pct": round(statistics.fmean(raw_gaps), 4),
                    "stem_ratio_pct": round(statistics.fmean(stem_pcts), 4),
                    "raw_mean_routes": round(statistics.fmean(raw_ks), 4),
                    "post_gap_pct": round(statistics.fmean(post_gaps), 4),
                    "post_mean_routes": round(statistics.fmean(post_ks), 4),
                    "postprocess_gain_pct_mean": round(statistics.fmean(post_gain_pcts), 4),
                }
            )
        gamma_deltas = [a - b for a, b in zip(per_mu_post_gain[0.40], per_mu_post_gain[0.0])]
        gamma_len_diffs = [a - b for a, b in zip(per_mu_raw_gain_len[0.40], per_mu_raw_gain_len[0.0])]
        out[sid] = {
            "distance_convention": conv,
            "positive_savings_only": True,
            "rows": suite_rows,
            "gamma_040_vs_000": _paired_bootstrap_stats(gamma_deltas, refs_list, gamma_len_diffs),
        }
    return out


def main() -> int:
    suites = _load_external()
    summary = {
        "radial_bounds_430": compute_radial_bounds_summary(suites),
        "nonmetric_bounds_174": compute_nonmetric_bounds_174(suites),
        "mu_ablation_430": compute_mu_ablation(suites),
    }
    out_dir = REPO / "build" / "ch3_math_repro"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "summary.json"
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
