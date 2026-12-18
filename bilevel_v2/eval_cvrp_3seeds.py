"""Evaluate all 3 independent DeepSeek-V4.1-Flash CVRP bilevel_v2 seeds on 32-case confirm & 12 public CVRPLIB."""
from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
from time import perf_counter

import numpy as np

from decision.data import valid
from finalbench import data as fb_data
from finalbench import fetch as fb_fetch
from paired import linux as plinux
from paired.protocol import ROOT, SEEDS, read, write

from .run_confirm_and_public import FINAL_LOCK, apply_holm, balanced_cvrp_confirm, paired_stats

V2_BASE = ROOT.parent / "bilevel-v2-evidence"


def _fmt_pct(v) -> str:
    return "    N/A" if v is None else f"{float(v):+7.4f}%"


def _hash_obj(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def main() -> None:
    plinux.BASE = V2_BASE
    plinux.stage()
    lock = read(V2_BASE / "lock.json")
    confirm_seed = int(lock["confirm_seed"])

    cvrp_seeds = {}
    for i, sd in enumerate(SEEDS, 1):
        wf = V2_BASE / f"cvrp-bilevel-v2-{sd}" / "winner.json"
        cvrp_seeds[f"bilevel_v2_s{i}"] = read(wf)["winner"]["entry"]

    # 1. 32-case balanced confirmation
    conf_dir = V2_BASE / "confirm_synthetic"
    panel = balanced_cvrp_confirm(confirm_seed)
    conf_panel_sha = _hash_obj({"seed": confirm_seed, "n": len(panel), "budgets": [c[-1] for c in panel]})
    sizes = [len(c[0]) - 1 for c in panel]
    arm_costs = {}
    for ref in ("classic", "direct1", "direct3", "guided1", "guided2", "guided3"):
        arm_costs[ref] = read(conf_dir / f"cvrp-{ref}.json")["costs"]
    for name, entry in cvrp_seeds.items():
        entry_sha = _hash_obj(entry)
        rp = conf_dir / f"cvrp-{name}.json"
        cached = None
        if rp.exists():
            saved = read(rp)
            if saved.get("entry_sha") == entry_sha and saved.get("panel_sha") == conf_panel_sha and len(saved.get("rows", [])) == len(panel):
                cached = saved
        if cached is not None:
            rows, costs = cached["rows"], cached["costs"]
        else:
            t0 = perf_counter()
            rows = plinux.evaluate("cvrp", entry, panel, seed=141)
            assert len(rows) == len(panel)
            costs = valid(panel, rows)
            write(rp, {"task": "cvrp", "arm": name, "entry_sha": entry_sha, "panel_sha": conf_panel_sha,
                       "costs": costs, "rows": rows, "wall_s": round(perf_counter() - t0, 2)})
        ok = sum(1 for c in costs if c is not None)
        r1000 = float(np.mean([r.get("rounds", 0) for r, sz in zip(rows, sizes) if sz == 1000]))
        arm_costs[name] = costs
        print(f"[CVRP-3SEED-CONFIRM] {name:14s} ok={ok}/{len(panel)} r@1000={r1000:.1f}", flush=True)

    conf_pairs = []
    for a in cvrp_seeds:
        for b in ("classic", "direct1", "direct3", "guided1", "guided2", "guided3"):
            st = paired_stats(arm_costs[a], arm_costs[b])
            conf_pairs.append({"task": "cvrp", "arm": a, "ref": b, **st})
    apply_holm(conf_pairs)
    write(conf_dir / "cvrp_3seeds_pairs.json", conf_pairs)
    with (conf_dir / "cvrp_3seeds_pairs.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["task", "arm", "ref", "n", "eq_pct", "tot_pct", "w_t_l", "ci_lo", "ci_hi", "p_wilcoxon", "p_holm"], extrasaction="ignore")
        w.writeheader()
        w.writerows(conf_pairs)
    print("\n=== CVRP 3-SEED CONFIRM PAIRS ===")
    for r in conf_pairs:
        if r["ref"] in ("classic", "direct1", "direct3"):
            print(f"  {r['arm']:13s} vs {r['ref']:8s} | eq={_fmt_pct(r['eq_pct'])} tot={_fmt_pct(r['tot_pct'])} W/T/L={r['w_t_l']:7s} CI=[{r['ci_lo']},{r['ci_hi']}] p_holm={r.get('p_holm')}")

    # 2. 12 public large-scale CVRPLIB (preserving both free-fleet and exact-k reference fleet counts)
    pub_dir = V2_BASE / "public_large"
    jobs = FINAL_LOCK["jobs"]
    pub_panel, meta = [], []
    for nm in fb_fetch.names:
        xy, w, q = fb_data.load(nm)
        rv, rk = fb_data.reference(nm)
        pub_panel.append((xy, w, q, float(jobs[nm])))
        meta.append({"name": nm, "n": len(xy) - 1, "budget_s": float(jobs[nm]), "ref": float(rv), "ref_k": int(rk)})
    pub_panel_sha = _hash_obj(meta)

    pub_costs = {}
    for ref in ("classic", "direct1", "direct3"):
        pub_costs[ref] = read(pub_dir / f"cvrp-{ref}.json")["costs"]
    fleet_rows = []
    for name, entry in cvrp_seeds.items():
        entry_sha = _hash_obj(entry)
        rp = pub_dir / f"cvrp-{name}.json"
        cached = None
        if rp.exists():
            saved = read(rp)
            if saved.get("entry_sha") == entry_sha and saved.get("panel_sha") == pub_panel_sha and len(saved.get("rows", [])) == len(pub_panel):
                cached = saved
        if cached is not None:
            rows, costs = cached["rows"], cached["costs"]
        else:
            t0 = perf_counter()
            rows = plinux.evaluate("cvrp", entry, pub_panel, seed=141)
            assert len(rows) == len(pub_panel)
            costs = valid(pub_panel, rows)
            write(rp, {"task": "cvrp", "arm": name, "entry_sha": entry_sha, "panel_sha": pub_panel_sha,
                       "costs": costs, "rows": rows, "wall_s": round(perf_counter() - t0, 2)})
        ok = sum(1 for c in costs if c is not None)
        gap = float(np.mean([(c / m["ref"] - 1.0) * 100.0 for c, m in zip(costs, meta) if c is not None])) if ok else None
        exact_k_matches = sum(1 for r, m in zip(rows, meta) if r.get("ok") and r.get("solution") and len(r["solution"]) == m["ref_k"])
        for r, m, c in zip(rows, meta, costs):
            k_used = len(r["solution"]) if (r.get("ok") and r.get("solution")) else None
            fleet_rows.append({"arm": name, "instance": m["name"], "ref_k": m["ref_k"], "used_k": k_used,
                               "exact_k_match": (k_used == m["ref_k"]), "cost": c, "ref": m["ref"]})
        pub_costs[name] = costs
        print(f"[CVRP-3SEED-PUBLIC]  {name:14s} ok={ok}/{len(pub_panel)} exact_k={exact_k_matches}/{len(pub_panel)} mean_gap={gap:.4f}%" if gap is not None else f"[CVRP-3SEED-PUBLIC] {name} N/A", flush=True)

    with (pub_dir / "cvrp_3seeds_fleet.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["arm", "instance", "ref_k", "used_k", "exact_k_match", "cost", "ref"])
        w.writeheader()
        w.writerows(fleet_rows)

    pub_pairs = []
    for a in cvrp_seeds:
        for b in ("classic", "direct1", "direct3"):
            st = paired_stats(pub_costs[a], pub_costs[b])
            pub_pairs.append({"task": "cvrp", "arm": a, "ref": b, **st})
    apply_holm(pub_pairs)
    write(pub_dir / "cvrp_3seeds_pairs.json", pub_pairs)
    with (pub_dir / "cvrp_3seeds_pairs.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["task", "arm", "ref", "n", "eq_pct", "tot_pct", "w_t_l", "ci_lo", "ci_hi", "p_wilcoxon", "p_holm"], extrasaction="ignore")
        w.writeheader()
        w.writerows(pub_pairs)
    print("\n=== CVRP 3-SEED PUBLIC LARGE PAIRS ===")
    for r in pub_pairs:
        print(f"  {r['arm']:13s} vs {r['ref']:8s} | eq={_fmt_pct(r['eq_pct'])} tot={_fmt_pct(r['tot_pct'])} W/T/L={r['w_t_l']:7s} CI=[{r['ci_lo']},{r['ci_hi']}] p_holm={r.get('p_holm')}")


if __name__ == "__main__":
    main()
