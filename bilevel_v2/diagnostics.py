"""Stage 2A (TSP A-F paradigm diagnostic) & Stage 2B (CVRP compiled fast diagnostic) on Linux sandbox."""
from __future__ import annotations

import json
from pathlib import Path
from time import perf_counter

import numpy as np

from agent_skill_loop.interface_design.tsp_v2 import CLASSIC_TSP_V2_PROGRAM, THEOREM_B2_ANALYTICAL_PROGRAM
from decision.data import balanced_cases, frozen, valid
from paired import linux as plinux

from .tsp_space import TspV2Config

EVIDENCE_DIR = Path("C:/Users/24294/Projects/bilevel-v2-evidence/diagnostics")


def _summarize_vs(costs: list[float | None], ref_costs: list[float | None], sizes: list[int]) -> dict:
    pairs = [(c, r, n) for c, r, n in zip(costs, ref_costs, sizes) if c is not None and r is not None and r > 0]
    if not pairs:
        return {"n": 0}
    gains = [(r - c) / r * 100.0 for c, r, _ in pairs]
    tot = (sum(r for _, r, _ in pairs) - sum(c for c, _, _ in pairs)) / sum(r for _, r, _ in pairs) * 100.0
    w = sum(1 for c, r, _ in pairs if c < r - 1e-9)
    t = sum(1 for c, r, _ in pairs if abs(c - r) <= 1e-9)
    l = sum(1 for c, r, _ in pairs if c > r + 1e-9)
    by_n = {}
    for sz in sorted(set(sizes)):
        sp = [(r - c) / r * 100.0 for c, r, n in pairs if n == sz]
        if sp:
            by_n[str(sz)] = round(float(np.mean(sp)), 4)
    return {
        "n": len(pairs),
        "eq_pct": round(float(np.mean(gains)), 4),
        "tot_pct": round(float(tot), 4),
        "w_t_l": f"{w}/{t}/{l}",
        "by_size": by_n,
    }


def run_tsp_diagnostic(out_dir: Path = EVIDENCE_DIR) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    plinux.BASE = out_dir.parent
    plinux.stage()
    panel = balanced_cases("tsp", "select")  # 8 cases: [150, 200, 500, 1000] x {uniform, clustered}
    sizes = [len(c[0]) for c in panel]
    frz = frozen("tsp")

    candidates = [
        ("classic", frz["classic"]),
        ("direct1", frz["direct1"]),
        ("direct2", frz["direct2"]),
        ("direct3", frz["direct3"]),
        ("A_gls_full", {
            "engine": "bilevel_v2",
            "config": TspV2Config({
                "init": "single_start", "candidate_graph": "alpha_1tree",
                "local_search": "two_three_or_opt", "paradigm": "gls", "perturbation": "standard_kick",
            }).to_dict(),
            "program": CLASSIC_TSP_V2_PROGRAM,
        }),
        ("B_gls_2or", {
            "engine": "bilevel_v2",
            "config": TspV2Config({
                "init": "single_start", "candidate_graph": "alpha_1tree",
                "local_search": "two_or_opt", "paradigm": "gls", "perturbation": "standard_kick",
            }).to_dict(),
            "program": CLASSIC_TSP_V2_PROGRAM,
        }),
        ("C_ms_gls", {
            "engine": "bilevel_v2",
            "config": TspV2Config({
                "init": "multi_start_diverse", "candidate_graph": "alpha_1tree",
                "local_search": "two_or_opt", "paradigm": "gls", "perturbation": "standard_kick",
            }).to_dict(),
            "program": CLASSIC_TSP_V2_PROGRAM,
        }),
        ("D_ss_geo_ils", {
            "engine": "bilevel_v2",
            "config": TspV2Config({
                "init": "single_start", "candidate_graph": "geometric_knn",
                "local_search": "two_or_opt", "paradigm": "ils", "perturbation": "standard_kick",
            }).to_dict(),
            "program": CLASSIC_TSP_V2_PROGRAM,
        }),
        ("E_ms_geo_ils", {
            "engine": "bilevel_v2",
            "config": TspV2Config({
                "init": "multi_start_diverse", "candidate_graph": "geometric_knn",
                "local_search": "two_or_opt", "paradigm": "ils", "perturbation": "standard_kick",
            }).to_dict(),
            "program": CLASSIC_TSP_V2_PROGRAM,
        }),
        ("E2_ms_alpha_ils_std", {
            "engine": "bilevel_v2",
            "config": TspV2Config({
                "init": "multi_start_diverse", "candidate_graph": "alpha_1tree",
                "local_search": "adaptive_depth", "paradigm": "ils", "perturbation": "standard_kick",
            }).to_dict(),
            "program": CLASSIC_TSP_V2_PROGRAM,
        }),
        ("F1_ms_alpha_ils_neutral", {
            "engine": "bilevel_v2",
            "config": TspV2Config({
                "init": "multi_start_diverse", "candidate_graph": "alpha_1tree",
                "local_search": "adaptive_depth", "paradigm": "ils", "perturbation": "guided_kick",
            }).to_dict(),
            "program": CLASSIC_TSP_V2_PROGRAM,
        }),
        ("F2_ms_alpha_ils_mathB2", {
            "engine": "bilevel_v2",
            "config": TspV2Config({
                "init": "multi_start_diverse", "candidate_graph": "alpha_1tree",
                "local_search": "adaptive_depth", "paradigm": "ils", "perturbation": "guided_kick",
            }).to_dict(),
            "program": THEOREM_B2_ANALYTICAL_PROGRAM,
        }),
    ]

    results = {}
    for name, entry in candidates:
        t0 = perf_counter()
        rows = plinux.evaluate("tsp", entry, panel, seed=141)
        costs = valid(panel, rows)
        dt = perf_counter() - t0
        ok = sum(1 for c in costs if c is not None)
        mean_rounds = float(np.mean([r.get("rounds", 0) for r in rows]))
        mean_kicks = float(np.mean([r.get("kicks", 0) for r in rows]))
        results[name] = {"costs": costs, "rows": rows, "ok": ok, "wall_s": round(dt, 2),
                         "mean_rounds": round(mean_rounds, 1), "mean_kicks": round(mean_kicks, 1)}
        print(f"[TSP-DIAG] {name:26s} ok={ok}/{len(panel)} wall={dt:5.1f}s rounds={mean_rounds:6.1f} kicks={mean_kicks:6.1f}", flush=True)

    summary = {}
    for name, res in results.items():
        summary[name] = {
            "ok": res["ok"],
            "mean_rounds": res["mean_rounds"],
            "mean_kicks": res["mean_kicks"],
            "vs_classic": _summarize_vs(res["costs"], results["classic"]["costs"], sizes),
            "vs_direct2": _summarize_vs(res["costs"], results["direct2"]["costs"], sizes),
            "vs_direct3": _summarize_vs(res["costs"], results["direct3"]["costs"], sizes),
        }
    (out_dir / "tsp_diag_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (out_dir / "tsp_diag_raw.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    return summary


def run_cvrp_diagnostic(out_dir: Path = EVIDENCE_DIR) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    plinux.BASE = out_dir.parent
    plinux.stage()
    # Balanced select panel: take 16 cases (each size 150,200,500,1000 x 4 orthogonal factor combos)
    full_panel = balanced_cases("cvrp", "select")  # 32 cases (8 per size)
    panel = [full_panel[i] for i in range(0, len(full_panel), 2)]  # 16 balanced cases (4 per size)
    sizes = [len(c[0]) - 1 for c in panel]
    frz = frozen("cvrp")

    candidates = [
        ("classic", frz["classic"]),
        ("direct1", frz["direct1"]),
        ("direct3", frz["direct3"]),
        ("cvrp_compiled_neutral", {
            "engine": "bilevel_v2",
            "spec": {"mode": "classic_compiled", "pulse": False, "use_finish": False, "long_route_adapt": False},
        }),
        ("cvrp_adaptive", {
            "engine": "bilevel_v2",
            "spec": {"mode": "adaptive", "pulse": False, "use_finish": True, "long_route_adapt": True},
        }),
        ("cvrp_adaptive_pulse", {
            "engine": "bilevel_v2",
            "spec": {"mode": "adaptive", "pulse": True, "use_finish": True, "long_route_adapt": True},
        }),
        ("cvrp_always_math", {
            "engine": "bilevel_v2",
            "spec": {"mode": "always", "pulse": False, "use_finish": True, "long_route_adapt": True},
        }),
    ]

    results = {}
    for name, entry in candidates:
        t0 = perf_counter()
        rows = plinux.evaluate("cvrp", entry, panel, seed=141)
        costs = valid(panel, rows)
        dt = perf_counter() - t0
        ok = sum(1 for c in costs if c is not None)
        r_1000 = [r.get("rounds", 0) for r, sz in zip(rows, sizes) if sz == 1000]
        mean_r1000 = float(np.mean(r_1000)) if r_1000 else 0.0
        results[name] = {"costs": costs, "rows": rows, "ok": ok, "wall_s": round(dt, 2), "rounds_1000": round(mean_r1000, 1)}
        print(f"[CVRP-DIAG] {name:24s} ok={ok}/{len(panel)} wall={dt:5.1f}s rounds@1000={mean_r1000:5.1f}", flush=True)

    summary = {}
    for name, res in results.items():
        summary[name] = {
            "ok": res["ok"],
            "rounds_1000": res["rounds_1000"],
            "vs_classic": _summarize_vs(res["costs"], results["classic"]["costs"], sizes),
            "vs_direct1": _summarize_vs(res["costs"], results["direct1"]["costs"], sizes),
            "vs_direct3": _summarize_vs(res["costs"], results["direct3"]["costs"], sizes),
        }
    (out_dir / "cvrp_diag_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (out_dir / "cvrp_diag_raw.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    return summary


if __name__ == "__main__":
    import sys
    mode = sys.argv[1] if len(sys.argv) > 1 else "both"
    if mode in ("tsp", "both"):
        s_tsp = run_tsp_diagnostic()
        print("\n=== TSP DIAGNOSTIC SUMMARY ===")
        for k, v in s_tsp.items():
            print(f"{k:26s} vs_classic={v['vs_classic'].get('eq_pct')} ({v['vs_classic'].get('w_t_l')}) | "
                  f"vs_d2={v['vs_direct2'].get('eq_pct')} ({v['vs_direct2'].get('w_t_l')}) | "
                  f"vs_d3={v['vs_direct3'].get('eq_pct')} ({v['vs_direct3'].get('w_t_l')}) | by_n(d3)={v['vs_direct3'].get('by_size')}")
    if mode in ("cvrp", "both"):
        s_cvrp = run_cvrp_diagnostic()
        print("\n=== CVRP DIAGNOSTIC SUMMARY ===")
        for k, v in s_cvrp.items():
            print(f"{k:24s} r1000={v['rounds_1000']:5.1f} | vs_classic={v['vs_classic'].get('eq_pct')} ({v['vs_classic'].get('w_t_l')}) | "
                  f"vs_d1={v['vs_direct1'].get('eq_pct')} ({v['vs_direct1'].get('w_t_l')}) | "
                  f"vs_d3={v['vs_direct3'].get('eq_pct')} ({v['vs_direct3'].get('w_t_l')})")
