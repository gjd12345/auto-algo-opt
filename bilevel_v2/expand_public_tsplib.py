"""Expand public large-scale TSPLIB benchmark from 5 to 12 official EUC_2D instances (1,002 to 5,934 cities)."""
from __future__ import annotations

import csv
import json
import math
import re
from pathlib import Path
from time import perf_counter

import numpy as np
import requests

from decision.data import frozen, valid
from finalbench import fetch as fb_fetch
from paired import linux as plinux
from paired.protocol import ROOT, SEEDS, read, write

from .run_confirm_and_public import apply_holm, paired_stats

V2_BASE = ROOT.parent / "bilevel-v2-evidence"
CACHE_DIR = ROOT.parent / "final-bench-evidence"

# 12 official EUC_2D TSPLIB95 large-scale instances with proven Concorde/TSPLIB optimal tour lengths
TSPLIB_12 = {
    "pr1002":  (259045, 4.0),
    "u1060":   (224094, 4.0),
    "d1291":   (50801,  4.0),
    "rl1304":  (252948, 4.0),
    "nrw1379": (56638,  4.0),
    "d1655":   (62128,  4.0),
    "vm1748":  (336556, 4.0),
    "rl1889":  (316536, 5.0),
    "pr2392":  (378032, 6.0),
    "pcb3038": (137694, 8.0),
    "fnl4461": (182566, 14.0),
    "rl5915":  (565530, 20.0),
}


def fetch_tsplib_12() -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    for nm in TSPLIB_12:
        p = CACHE_DIR / f"{nm}.tsp"
        if p.exists():
            continue
        url = f"https://raw.githubusercontent.com/mastqe/tsplib/master/{nm}.tsp"
        r = requests.get(url, timeout=30)
        r.raise_for_status()
        assert b"NODE_COORD_SECTION" in r.content and b"EUC_2D" in r.content
        p.write_bytes(r.content)
        print(f"[FETCH] downloaded {nm}.tsp ({len(r.content)} bytes)", flush=True)


def load_tsp_file(name: str):
    raw = (CACHE_DIR / f"{name}.tsp").read_text(encoding="utf-8", errors="replace")
    assert "EUC_2D" in raw
    n = int(re.search(r"DIMENSION\s*:\s*(\d+)", raw)[1])
    rows = [x.split() for x in raw.split("NODE_COORD_SECTION")[1].strip().splitlines()[:n]]
    assert [int(r[0]) for r in rows] == list(range(1, n + 1))
    xy = [list(map(float, r[1:3])) for r in rows]
    return xy, None, 0


def run_tsplib_12() -> dict:
    fetch_tsplib_12()
    plinux.BASE = V2_BASE
    plinux.stage()
    out_dir = V2_BASE / "public_tsplib12"
    out_dir.mkdir(parents=True, exist_ok=True)

    lock = read(V2_BASE / "lock.json")
    eval_arms = ["classic", "direct1", "direct2", "direct3", "bilevel_v2_s1", "bilevel_v2_s2", "bilevel_v2_s3"]

    panel = []
    meta = []
    for nm, (opt_val, budget_s) in TSPLIB_12.items():
        xy, w, q = load_tsp_file(nm)
        panel.append((xy, w, q, budget_s))
        meta.append({"name": nm, "n": len(xy), "budget_s": budget_s, "ref": float(opt_val)})

    arm_costs = {}
    arm_gaps = {}
    case_rows = []
    import hashlib
    panel_sha = hashlib.sha256(json.dumps([(m["name"], m["n"], m["budget_s"], m["ref"]) for m in meta]).encode()).hexdigest()
    for name in eval_arms:
        entry = lock["plans"]["tsp"][name]
        entry_sha = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()
        rp = out_dir / f"tsp12-{name}.json"
        if rp.exists():
            saved = read(rp)
            if saved.get("entry_sha") == entry_sha and saved.get("panel_sha") == panel_sha and len(saved.get("rows", [])) == len(panel):
                rows, costs = saved["rows"], saved["costs"]
            else:
                saved = None
        else:
            saved = None
        if saved is None:
            t0 = perf_counter()
            rows = plinux.evaluate("tsp", entry, panel, seed=141)
            assert len(rows) == len(panel)
            costs = valid(panel, rows)
            write(rp, {"arm": name, "entry_sha": entry_sha, "panel_sha": panel_sha, "costs": costs, "rows": rows, "wall_s": round(perf_counter() - t0, 2)})
        ok = sum(1 for c in costs if c is not None)
        gaps = [(c / m["ref"] - 1.0) * 100.0 for c, m in zip(costs, meta) if c is not None]
        mean_gap = round(float(np.mean(gaps)), 4) if gaps else None
        arm_costs[name] = costs
        arm_gaps[name] = {"ok": ok, "total": len(panel), "mean_gap_pct": mean_gap}
        print(f"[TSPLIB-12] {name:14s} ok={ok}/{len(panel)} mean_gap={mean_gap}%", flush=True)
        for m, c, r in zip(meta, costs, rows):
            case_rows.append({
                "instance": m["name"], "n": m["n"], "budget_s": m["budget_s"], "ref": m["ref"],
                "arm": name, "cost": c,
                "gap_pct": round((c / m["ref"] - 1.0) * 100.0, 4) if c is not None else None,
                "elapsed_s": round(float(r.get("elapsed", 0.0)), 3),
                "ok": bool(r.get("ok", False)),
                "rounds": int(r.get("rounds", 0)),
            })

    b_arms = [k for k in arm_costs if k.startswith("bilevel_v2")]
    r_arms = [k for k in arm_costs if not k.startswith("bilevel_v2")]
    pairs = []
    for a in b_arms:
        for b in r_arms:
            st = paired_stats(arm_costs[a], arm_costs[b])
            pairs.append({"arm": a, "ref": b, **st})
    apply_holm(pairs)
    summary = {"arms": arm_gaps, "pairs": pairs}
    write(out_dir / "summary.json", summary)
    with (out_dir / "cases.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["instance", "n", "budget_s", "ref", "arm", "cost", "gap_pct", "elapsed_s", "ok", "rounds"])
        w.writeheader()
        w.writerows(case_rows)
    with (out_dir / "pairs.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["arm", "ref", "n", "eq_pct", "tot_pct", "w_t_l", "ci_lo", "ci_hi", "p_wilcoxon", "p_holm"], extrasaction="ignore")
        w.writeheader()
        w.writerows(pairs)
    for r in pairs:
        print(f"  {r['arm']:13s} vs {r['ref']:8s} | eq={r['eq_pct']:+7.4f}% tot={r['tot_pct']:+7.4f}% W/T/L={r['w_t_l']:7s} CI=[{r['ci_lo']},{r['ci_hi']}] p_holm={r.get('p_holm')}")
    return summary


if __name__ == "__main__":
    run_tsplib_12()
