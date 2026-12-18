"""Stage 5: Formal CVRP selection, SHA-256 lock, serial Linux confirmation, and 17 public large-scale benchmarks."""
from __future__ import annotations

import csv
import hashlib
import json
import math
from pathlib import Path
from time import perf_counter

import numpy as np
from scipy.stats import wilcoxon

from decision.data import balanced_cases, frozen, valid
from finalbench import data as fb_data
from finalbench import fetch as fb_fetch
from paired import linux as plinux
from paired.protocol import ROOT, SEEDS, read, write

V2_BASE = ROOT.parent / "bilevel-v2-evidence"
FINAL_LOCK = read(ROOT / "finalbench/lock.json")


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def balanced_tsp_confirm(seed: int = 202612181) -> list:
    """24 fresh orthogonal TSP confirm cases: [150, 200, 500, 1000] x 3 replicates x {uniform, clustered}."""
    rng = np.random.default_rng(seed + 1)
    sizes = (150, 200, 500, 1000)
    times = (0.6, 0.75, 2.0, 4.0)
    panel = []
    for _rep in range(3):
        for n, seconds in zip(sizes, times):
            uniform = rng.integers(0, 10001, (n, 2))
            k = max(6, round(math.sqrt(n) * 0.6))
            centers = rng.integers(600, 9400, (k, 2))
            clustered = centers[rng.integers(k, size=n)] + rng.normal(0, 380, (n, 2))
            panel.append((uniform.tolist(), None, 0, seconds))
            panel.append((np.clip(np.rint(clustered), 0, 10000).astype(int).tolist(), None, 0, seconds))
    return panel


def balanced_cvrp_confirm(seed: int = 202612181) -> list:
    """32 fresh orthogonal CVRP confirm cases: [150, 200, 500, 1000] x {uniform, clustered} x {centre, eccentric} x {tight, loose}."""
    return balanced_cases("cvrp", "confirm", seed=seed)


def select_cvrp_v2() -> dict:
    """Formal selection of CVRP bilevel_v2 candidate on the full 32-case balanced selection panel."""
    out_dir = V2_BASE / "cvrp-bilevel-v2"
    out_dir.mkdir(parents=True, exist_ok=True)
    winner_path = out_dir / "winner.json"
    if winner_path.exists():
        return read(winner_path)

    plinux.BASE = V2_BASE
    plinux.stage()
    sel_panel = balanced_cases("cvrp", "select")  # 32 balanced cases: 150, 200, 500, 1000

    candidates = [
        ("classic", {}),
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

    base_costs = None
    sel_rows = []
    for idx, (name, entry) in enumerate(candidates):
        t0 = perf_counter()
        rows = plinux.evaluate("cvrp", entry, sel_panel, seed=141)
        costs = valid(sel_panel, rows)
        if name == "classic":
            base_costs = costs
        assert base_costs is not None
        ok = sum(1 for c in costs if c is not None)
        ratio = float(np.mean([c / b if c is not None else 10.0 for c, b in zip(costs, base_costs)]))
        rec = {
            "name": name,
            "ok": ok,
            "total": len(sel_panel),
            "select_score": ratio,
            "costs": costs,
            "wall_s": round(perf_counter() - t0, 2),
            "entry": entry,
        }
        sel_rows.append(rec)
        write(out_dir / f"select-{idx:02d}-{name}.json", {"summary": rec, "rows": rows})
        print(f"[CVRP-SELECT] {name:24s} ok={ok}/{len(sel_panel)} ratio={ratio:.6f} wall={rec['wall_s']}s", flush=True)

    # Pick lowest ratio among candidates with 100% ok rate (tie-break to classic)
    valid_cands = [r for r in sel_rows if r["ok"] == len(sel_panel)]
    valid_cands.sort(key=lambda r: (r["select_score"], 0 if r["name"] == "classic" else 1))
    best = valid_cands[0]
    payload = {"winner": best, "selection_table": sel_rows}
    write(winner_path, payload)
    print(f"[CVRP-SELECT] FROZEN WINNER: {best['name']} ratio={best['select_score']:.6f}", flush=True)
    return payload


def freeze_lock(confirm_seed: int = 202612181) -> str:
    """Freeze lock.json (SHA-256 of all code and selected winners) BEFORE running confirm/public benchmarks."""
    lock_path = V2_BASE / "lock.json"
    if lock_path.exists():
        return _sha(lock_path)

    cvrp_win = select_cvrp_v2()["winner"]
    tsp_wins = {}
    for i, sd in enumerate(SEEDS, 1):
        wf = V2_BASE / f"tsp-bilevel-v2-{sd}" / "winner.json"
        if not wf.exists():
            raise FileNotFoundError(f"Missing TSP bilevel v2 winner: {wf}")
        tsp_wins[f"bilevel_v2_s{i}"] = read(wf)["winner"]["entry"]

    cvrp_frz = frozen("cvrp")
    tsp_frz = frozen("tsp")

    plans = {
        "cvrp": {
            "classic": cvrp_frz["classic"],
            "direct1": cvrp_frz["direct1"],
            "direct3": cvrp_frz["direct3"],
            "guided1": cvrp_frz["guided1"],
            "guided2": cvrp_frz["guided2"],
            "guided3": cvrp_frz["guided3"],
            "bilevel_v2": cvrp_win["entry"],
        },
        "tsp": {
            "classic": tsp_frz["classic"],
            "direct1": tsp_frz["direct1"],
            "direct2": tsp_frz["direct2"],
            "direct3": tsp_frz["direct3"],
            "guided1": tsp_frz["guided1"],
            "guided2": tsp_frz["guided2"],
            "guided3": tsp_frz["guided3"],
            **tsp_wins,
        },
    }

    plinux.BASE = V2_BASE
    plinux.stage()
    files = (
        list((V2_BASE / "lib").rglob("*.py"))
        + list((ROOT / "bilevel_v2").glob("*.py"))
        + list((ROOT / "decision").glob("*.py"))
        + list((ROOT / "paired").glob("*.py"))
    )
    sources = {str(p): _sha(p) for p in sorted(set(files))}
    write(lock_path, {"confirm_seed": confirm_seed, "plans": plans, "sources": sources})
    h = _sha(lock_path)
    print(f"[LOCK] Froze {lock_path} sha256={h}", flush=True)
    return h


def paired_stats(costs_a: list[float | None], costs_b: list[float | None]) -> dict:
    """Paired common-feasible statistics: equal-weighted %, total sum %, W/T/L, 10k bootstrap 95% CI, Wilcoxon p."""
    pairs = [(a, b) for a, b in zip(costs_a, costs_b) if a is not None and b is not None and b > 0]
    n = len(pairs)
    if n == 0:
        return {"n": 0, "eq_pct": None, "tot_pct": None, "w": 0, "t": 0, "l": 0, "w_t_l": "0/0/0", "ci_lo": None, "ci_hi": None, "p_wilcoxon": None}
    gains = np.array([(b - a) / b * 100.0 for a, b in pairs], dtype=np.float64)
    eq = float(np.mean(gains))
    tot = float((sum(b for _, b in pairs) - sum(a for a, _ in pairs)) / sum(b for _, b in pairs) * 100.0)
    w = int(np.sum(gains > 1e-12))
    t = int(np.sum(np.abs(gains) <= 1e-12))
    l = int(np.sum(gains < -1e-12))
    rng = np.random.default_rng(141)
    idx = rng.integers(0, n, size=(10000, n))
    boot = np.mean(gains[idx], axis=1)
    ci_lo, ci_hi = float(np.percentile(boot, 2.5)), float(np.percentile(boot, 97.5))
    nz = gains[np.abs(gains) > 1e-12]
    if len(nz) >= 1:
        try:
            p_val = float(wilcoxon(nz, alternative="two-sided", method="auto").pvalue)
        except Exception:
            p_val = 1.0
    else:
        p_val = 1.0
    return {
        "n": n, "eq_pct": round(eq, 4), "tot_pct": round(tot, 4),
        "w": w, "t": t, "l": l, "w_t_l": f"{w}/{t}/{l}",
        "ci_lo": round(ci_lo, 4), "ci_hi": round(ci_hi, 4),
        "p_wilcoxon": p_val,
    }


def apply_holm(rows: list[dict], key: str = "p_wilcoxon") -> None:
    indexed = [(i, r[key]) for i, r in enumerate(rows) if r.get(key) is not None]
    indexed.sort(key=lambda x: x[1])
    m = len(indexed)
    running = 0.0
    for rank, (idx, p) in enumerate(indexed):
        adj = min(1.0, p * (m - rank))
        running = max(running, adj)
        rows[idx]["p_holm"] = float(running)


def run_synthetic_confirm() -> dict:
    lock = read(V2_BASE / "lock.json")
    seed = int(lock["confirm_seed"])
    out_dir = V2_BASE / "confirm_synthetic"
    out_dir.mkdir(parents=True, exist_ok=True)
    plinux.BASE = V2_BASE

    summary = {}
    for task in ("cvrp", "tsp"):
        panel = balanced_cvrp_confirm(seed) if task == "cvrp" else balanced_tsp_confirm(seed)
        sizes = [len(c[0]) - int(task == "cvrp") for c in panel]
        arm_costs = {}
        arm_meta = {}
        for name, entry in lock["plans"][task].items():
            if entry is None:
                continue
            res_path = out_dir / f"{task}-{name}.json"
            if res_path.exists():
                saved = read(res_path)
                rows = saved["rows"]
                costs = saved["costs"]
            else:
                t0 = perf_counter()
                rows = plinux.evaluate(task, entry, panel, seed=141)
                costs = valid(panel, rows)
                write(res_path, {"task": task, "arm": name, "costs": costs, "rows": rows, "wall_s": round(perf_counter() - t0, 2)})
            ok = sum(1 for c in costs if c is not None)
            r1000 = [r.get("rounds", 0) for r, sz in zip(rows, sizes) if sz == 1000]
            arm_costs[name] = costs
            arm_meta[name] = {"ok": ok, "total": len(panel), "rounds_1000": round(float(np.mean(r1000)), 1) if r1000 else 0.0}
            print(f"[CONFIRM-{task.upper()}] {name:14s} ok={ok}/{len(panel)} r@1000={arm_meta[name]['rounds_1000']}", flush=True)

        # Pairwise comparisons: all bilevel_v2 arms vs classic, direct1..3, guided1..3
        bilevel_arms = [k for k in arm_costs if k.startswith("bilevel_v2")]
        ref_arms = [k for k in arm_costs if not k.startswith("bilevel_v2")]
        pair_rows = []
        for a in bilevel_arms:
            for b in ref_arms:
                st = paired_stats(arm_costs[a], arm_costs[b])
                by_sz = {}
                for sz in sorted(set(sizes)):
                    ca = [c for c, s in zip(arm_costs[a], sizes) if s == sz]
                    cb = [c for c, s in zip(arm_costs[b], sizes) if s == sz]
                    by_sz[str(sz)] = paired_stats(ca, cb)["eq_pct"]
                pair_rows.append({"task": task, "arm": a, "ref": b, **st, "by_size": by_sz})
        apply_holm(pair_rows)
        summary[task] = {"arms": arm_meta, "pairs": pair_rows}

    write(out_dir / "summary.json", summary)
    with (out_dir / "pairs.csv").open("w", newline="", encoding="utf-8") as f:
        fields = ["task", "arm", "ref", "n", "eq_pct", "tot_pct", "w_t_l", "ci_lo", "ci_hi", "p_wilcoxon", "p_holm"]
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for task in ("cvrp", "tsp"):
            for r in summary[task]["pairs"]:
                w.writerow(r)
    return summary


def run_public_large_benchmarks() -> dict:
    """Evaluate all 17 public large-scale instances (CVRPLIB 12 up to 6,000 + TSPLIB 5 up to 5,915) on Linux."""
    lock = read(V2_BASE / "lock.json")
    out_dir = V2_BASE / "public_large"
    out_dir.mkdir(parents=True, exist_ok=True)
    plinux.BASE = V2_BASE

    jobs = FINAL_LOCK["jobs"]
    cvrp_names = list(fb_fetch.names.keys())
    tsp_names = list(fb_fetch.opt.keys())

    # Build panels & verify public references
    panels = {"cvrp": [], "tsp": []}
    meta_cases = {"cvrp": [], "tsp": []}
    for nm in cvrp_names:
        xy, w, q = fb_data.load(nm)
        ref_val, ref_k = fb_data.reference(nm)
        b = float(jobs[nm])
        panels["cvrp"].append((xy, w, q, b))
        meta_cases["cvrp"].append({"name": nm, "n": len(xy) - 1, "budget_s": b, "ref": float(ref_val), "ref_k": int(ref_k)})
    for nm in tsp_names:
        xy, w, q = fb_data.load(nm)
        ref_val, _ = fb_data.reference(nm)
        b = float(jobs[nm])
        panels["tsp"].append((xy, w, q, b))
        meta_cases["tsp"].append({"name": nm, "n": len(xy), "budget_s": b, "ref": float(ref_val), "ref_k": 0})

    summary = {}
    all_case_rows = []
    for task in ("cvrp", "tsp"):
        panel = panels[task]
        mc = meta_cases[task]
        # Evaluate classic, direct1..3, and bilevel_v2 arms (plus best historical guided for reference)
        eval_arms = [k for k in lock["plans"][task] if k == "classic" or k.startswith("direct") or k.startswith("bilevel_v2")]
        arm_costs = {}
        arm_gaps = {}
        for name in eval_arms:
            entry = lock["plans"][task][name]
            if entry is None:
                continue
            res_path = out_dir / f"{task}-{name}.json"
            if res_path.exists():
                saved = read(res_path)
                rows = saved["rows"]
                costs = saved["costs"]
            else:
                t0 = perf_counter()
                rows = plinux.evaluate(task, entry, panel, seed=141)
                costs = valid(panel, rows)
                write(res_path, {"task": task, "arm": name, "costs": costs, "rows": rows, "wall_s": round(perf_counter() - t0, 2)})
            ok = sum(1 for c in costs if c is not None)
            gaps = [(c / m["ref"] - 1.0) * 100.0 for c, m in zip(costs, mc) if c is not None]
            mean_gap = round(float(np.mean(gaps)), 4) if gaps else None
            arm_costs[name] = costs
            arm_gaps[name] = {"ok": ok, "total": len(panel), "mean_gap_pct": mean_gap}
            print(f"[PUBLIC-{task.upper()}] {name:14s} ok={ok}/{len(panel)} mean_gap={mean_gap}%", flush=True)
            for m, c, r in zip(mc, costs, rows):
                all_case_rows.append({
                    "task": task, "instance": m["name"], "n": m["n"], "budget_s": m["budget_s"],
                    "ref": m["ref"], "arm": name, "cost": c,
                    "gap_pct": round((c / m["ref"] - 1.0) * 100.0, 4) if c is not None else None,
                    "elapsed_s": round(float(r.get("elapsed", 0.0)), 3),
                    "ok": bool(r.get("ok", False)),
                    "rounds": int(r.get("rounds", 0)),
                })

        bilevel_arms = [k for k in arm_costs if k.startswith("bilevel_v2")]
        ref_arms = [k for k in arm_costs if not k.startswith("bilevel_v2")]
        pair_rows = []
        for a in bilevel_arms:
            for b in ref_arms:
                st = paired_stats(arm_costs[a], arm_costs[b])
                pair_rows.append({"task": task, "arm": a, "ref": b, **st})
        apply_holm(pair_rows)
        summary[task] = {"arms": arm_gaps, "pairs": pair_rows}

    write(out_dir / "summary.json", summary)
    with (out_dir / "cases.csv").open("w", newline="", encoding="utf-8") as f:
        fields = ["task", "instance", "n", "budget_s", "ref", "arm", "cost", "gap_pct", "elapsed_s", "ok", "rounds"]
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(all_case_rows)
    with (out_dir / "pairs.csv").open("w", newline="", encoding="utf-8") as f:
        fields = ["task", "arm", "ref", "n", "eq_pct", "tot_pct", "w_t_l", "ci_lo", "ci_hi", "p_wilcoxon", "p_holm"]
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for task in ("cvrp", "tsp"):
            for r in summary[task]["pairs"]:
                w.writerow(r)
    return summary


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    if cmd in ("select_cvrp", "all"):
        select_cvrp_v2()
    if cmd in ("lock", "all"):
        freeze_lock()
    if cmd in ("confirm", "all"):
        s1 = run_synthetic_confirm()
        print("\n=== SYNTHETIC CONFIRM SUMMARY ===")
        for t in ("cvrp", "tsp"):
            for r in s1[t]["pairs"]:
                print(f"{t:4s} {r['arm']:13s} vs {r['ref']:8s} | eq={r['eq_pct']:+7.4f}% tot={r['tot_pct']:+7.4f}% W/T/L={r['w_t_l']:7s} CI=[{r['ci_lo']},{r['ci_hi']}] p_holm={r.get('p_holm')}")
    if cmd in ("public", "all"):
        s2 = run_public_large_benchmarks()
        print("\n=== PUBLIC LARGE-SCALE BENCHMARK SUMMARY ===")
        for t in ("cvrp", "tsp"):
            print(f"--- {t.upper()} mean gap to BKS/OPT ---")
            for k, v in s2[t]["arms"].items():
                print(f"  {k:14s}: ok={v['ok']}/{v['total']} gap={v['mean_gap_pct']}%")
            for r in s2[t]["pairs"]:
                print(f"  {r['arm']:13s} vs {r['ref']:8s} | eq={r['eq_pct']:+7.4f}% tot={r['tot_pct']:+7.4f}% W/T/L={r['w_t_l']:7s} CI=[{r['ci_lo']},{r['ci_hi']}]")
