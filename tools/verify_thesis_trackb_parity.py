"""Read-only parity verifier matching public Track B Wave 1 & C1 reports to thesis tables."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
SEEDS = ("20261124", "20261125", "20261126")
SUITE_430_PROFILES = (
    "cvrp_ext_eohs_256",
    "cvrp_ext_cvrplib_abp_74",
    "cvrp_ext_cvrplib_x_100",
)
SUITE_174_PROFILES = (
    "cvrp_ext_cvrplib_abp_74",
    "cvrp_ext_cvrplib_x_100",
)


def _sample_std(values: list[float]) -> float:
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def verify_c1_pyvrp_parity(report_path: Path) -> dict[str, Any]:
    """Verify Table 6-3 PyVRP 0.14.1 R vs F & post-hoc Exact-K numbers."""
    data = _load_json(report_path)
    runs = data["pyvrp_dual_endpoint_reference"]["runs"]
    b500_430: list[int] = []
    b2000_430: list[int] = []
    for run_id, run in sorted(runs.items()):
        ret = run["returned_before_deadline"]["suites"]
        r_430 = sum(ret[p]["free_fleet"]["completed_count"] for p in SUITE_430_PROFILES)
        assert r_430 == 0, f"{run_id}: expected R=0/430, got {r_430}"

        fb = run["feasible_before_deadline"]["suites"]
        f_ek_174 = sum(fb[p]["exact-k"]["completed_count"] for p in SUITE_174_PROFILES)
        f_ek_430 = sum(fb[p]["exact-k"]["completed_count"] for p in SUITE_430_PROFILES)
        if run_id.endswith("_b500"):
            assert f_ek_174 == 168, f"{run_id}: expected 168/174, got {f_ek_174}"
            b500_430.append(f_ek_430)
        elif run_id.endswith("_b2000"):
            assert f_ek_174 == 170, f"{run_id}: expected 170/174, got {f_ek_174}"
            b2000_430.append(f_ek_430)

    assert (min(b500_430), max(b500_430)) == (419, 421), f"b500 430 Exact-K: {b500_430}"
    assert (min(b2000_430), max(b2000_430)) == (419, 422), f"b2000 430 Exact-K: {b2000_430}"
    return {"b500_430_ek": b500_430, "b2000_430_ek": b2000_430}


def verify_star5_parity(report_path: Path) -> dict[str, Any]:
    """Verify Table 6-4 star5 metrics and print sanitized request/audit counts."""
    data = _load_json(report_path)
    assert data["realized_request_spend"] == 1500
    assert data["total_request_cap"] == 1500

    cells_by_key = {(c["arm"], str(c["seed"])): c for c in data["cells"]}
    surpass_arm1 = [cells_by_key[("arm_1_math_loop", s)]["requests_to_surpass_baseline"] for s in SEEDS]
    assert surpass_arm1 == [3, 5, 1], f"arm_1 surpass={surpass_arm1}"

    arm1_ctx = sorted({
        audit["total_chars"]
        for s in SEEDS
        for audit in cells_by_key[("arm_1_math_loop", s)]["context_audits"]
    })
    assert (arm1_ctx[0], arm1_ctx[-1]) == (712, 744), f"arm_1 ctx={arm1_ctx}"

    arm4_ctx = sorted({
        audit["total_chars"]
        for s in SEEDS
        for audit in cells_by_key[("arm_4_full_framework", s)]["context_audits"]
    })
    assert arm4_ctx == [1875], f"arm_4 ctx={arm4_ctx}"

    per_arm_counts: dict[str, dict[str, Any]] = {}
    for arm in (
        "arm_0_blackbox",
        "arm_1_math_loop",
        "arm_2_kb_365",
        "arm_3_offline_principle_mem",
        "arm_4_full_framework",
    ):
        per_arm_counts[arm] = {
            "request_spend": [cells_by_key[(arm, s)]["realized_request_spend"] for s in SEEDS],
            "proposal_audits": [len(cells_by_key[(arm, s)]["proposal_audits"]) for s in SEEDS],
        }

    q36_blind = data["quality"]["36"]["blind_120"]["by_seed"]
    q100_blind = data["quality"]["100"]["blind_120"]["by_seed"]
    q100_430 = data["quality"]["100"]["external_430"]["by_seed"]

    arm0_b100_blind = [q100_blind[s]["free_fleet"]["solvers"]["arm_0_blackbox"]["relative_gap_pct"] for s in SEEDS]
    arm1_b36_blind = [q36_blind[s]["free_fleet"]["solvers"]["arm_1_math_loop"]["relative_gap_pct"] for s in SEEDS]
    arm1_b100_blind = [q100_blind[s]["free_fleet"]["solvers"]["arm_1_math_loop"]["relative_gap_pct"] for s in SEEDS]
    arm0_b100_430 = [q100_430[s]["free_fleet"]["solvers"]["arm_0_blackbox"]["relative_gap_pct"] for s in SEEDS]
    arm1_b100_430 = [q100_430[s]["free_fleet"]["solvers"]["arm_1_math_loop"]["relative_gap_pct"] for s in SEEDS]

    assert round(sum(arm1_b36_blind) / 3, 4) == -20.1627
    assert round(_sample_std(arm1_b36_blind), 4) == 0.2299
    assert round(sum(arm1_b100_blind) / 3, 4) == -20.2762
    assert round(_sample_std(arm1_b100_blind), 4) == 0.1814
    std_ratio_blind = _sample_std(arm0_b100_blind) / _sample_std(arm1_b100_blind)
    assert round(std_ratio_blind, 2) == 4.55

    assert round(sum(arm1_b100_430) / 3, 4) == 4.6536
    assert round(_sample_std(arm1_b100_430), 4) == 0.0356
    std_ratio_430 = _sample_std(arm0_b100_430) / _sample_std(arm1_b100_430)
    assert round(std_ratio_430, 2) == 8.77

    return {
        "realized_request_spend": data["realized_request_spend"],
        "arm1_surpass": surpass_arm1,
        "std_ratio_blind": round(std_ratio_blind, 2),
        "std_ratio_430": round(std_ratio_430, 2),
        "per_arm_counts": per_arm_counts,
    }


def verify_transfer_and_bstop_parity(transfer_path: Path, bstop_path: Path) -> dict[str, Any]:
    """Verify Table 6-5 transfer (432 req) and b_stop_clean (282/300 req) metrics."""
    tr = _load_json(transfer_path)
    assert tr["realized_request_spend"] == 432
    assert tr["total_request_cap"] == 432

    tsp_deltas: list[float] = []
    tsp_pvals: list[float] = []
    for s in SEEDS:
        ov = tr["transfer_quality"]["tsp_l2"]["by_seed"][s]["paired"]["overall"]
        tsp_deltas.append(round(ov["rel_gain_vs_baseline_pct"], 4))
        tsp_pvals.append(ov["wilcoxon_signed_rank"]["p_two_sided"])
        bpp_ov = tr["transfer_quality"]["bpp_offline"]["by_seed"][s]["paired"]["overall"]
        assert round(bpp_ov["candidate_mean"], 4) == 28.9167
        assert bpp_ov["wtl_candidate_vs_baseline"] == {"wins": 0, "ties": 36, "losses": 0}

    assert tsp_deltas == [0.8306, -0.8283, -0.1671]
    assert round(min(tsp_pvals) * 3, 4) == 0.0729

    bs = _load_json(bstop_path)
    assert bs["realized_request_spend"] == 282
    assert bs["total_request_cap"] == 300
    spends = [next(c["realized_request_spend"] for c in bs["cells"] if str(c["seed"]) == s) for s in SEEDS]
    assert spends == [91, 91, 100]
    blind_deltas = [round(bs["quality"][s]["blind_120"]["free_fleet"]["delta_gap_percentage_points"], 4) for s in SEEDS]
    assert blind_deltas == [-0.2300, 0.2379, -0.6715]
    return {"tsp_deltas": tsp_deltas, "bstop_spends": spends, "bstop_blind_deltas": blind_deltas}


def main() -> int:
    c1_summary = verify_c1_pyvrp_parity(
        ROOT / "experiments/milestone6_wave3_c1_exact_k/c1_offline/c1_offline_430_report.json"
    )
    star5_summary = verify_star5_parity(ROOT / "experiments/trackb_wave1/star5/report.json")
    t_b_summary = verify_transfer_and_bstop_parity(
        ROOT / "experiments/trackb_wave1/transfer/report.json",
        ROOT / "experiments/trackb_wave1/b_stop_clean/report.json",
    )
    print("PARITY_OK")
    print("C1 PyVRP:", json.dumps(c1_summary, sort_keys=True))
    print("Track B star5:", json.dumps(star5_summary, sort_keys=True))
    print("Track B transfer+bstop:", json.dumps(t_b_summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
