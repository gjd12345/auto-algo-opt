"""Run pre-locked unseen confirmation panels, same-structure rule attributions, and CVRP public fleet export.

Zero new paid LLM calls. Strictly serial exclusive WSL Linux execution for timing fidelity.
Reads all frozen artifacts and unseen confirmation seeds from final_release_lock.json.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
from pathlib import Path
from time import perf_counter
from typing import Any

import numpy as np

from agent_skill_loop.interface_design import obp_v2 as obp
from decision.data import valid
from finalbench import data as fb_data
from finalbench import fetch as fb_fetch
from paired import linux as plinux
from paired.protocol import ROOT, read, write

from .obp_fast import run_classic_obp, verify_obp_strict
from .obp_paired import (
    OBP_SLATE_BY_ID,
    THEOREM_C3_OA_PROGRAM,
    build_obp_panel,
    evaluate_obp_linux,
    run_obp_isolated_pipe,
)
from .run_confirm_and_public import FINAL_LOCK, apply_holm, balanced_tsp_confirm, paired_stats
from agent_skill_loop.interface_design.tsp_v2 import (
    CLASSIC_TSP_V2_PROGRAM as NEUTRAL_TSP_PROGRAM,
    THEOREM_B2_ANALYTICAL_PROGRAM as THEOREM_B2_TSP_PROGRAM,
)
from .tsp_space import TspV2Config

V2_BASE = ROOT.parent / "bilevel-v2-evidence"
AUDIT_DIR = V2_BASE / "final_audit_v3"
FRESH_DIR = AUDIT_DIR / "fresh_confirm"
HANDOFF_DATA = ROOT / "docs/bilevel-v2-handoff/data"


def _hash_obj(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode("utf-8")).hexdigest()


def _code_bundle_sha() -> str:
    files = sorted(
        list((ROOT / "bilevel_v2").glob("*.py"))
        + list((ROOT / "decision").glob("*.py"))
        + list((ROOT / "paired").glob("*.py"))
    )
    h = hashlib.sha256()
    for p in files:
        h.update(str(p.relative_to(ROOT)).encode("utf-8"))
        h.update(p.read_bytes())
    return h.hexdigest()


def independent_cvrp_confirm(seed: int) -> tuple[list, list[dict[str, Any]]]:
    """32 truly independent-geometry CVRP cases: EVERY cell draws its own fresh coordinates & demands.

    Covers [150, 200, 500, 1000] x {uniform, clustered} x {centre, eccentric} x {tight, loose} = 32 cases.
    Fixes the shared-base-geometry correlation of balanced_cases.
    """
    sizes = (150, 200, 500, 1000)
    times = (0.6, 0.75, 2.0, 4.0)
    panel = []
    meta = []
    idx = 0
    for n, seconds in zip(sizes, times):
        for geom in ("uniform", "clustered"):
            for depot_pos in ("centre", "eccentric"):
                for cap_regime in ("tight", "loose"):
                    rng = np.random.default_rng(int(seed) + idx * 1009 + 17)
                    if geom == "uniform":
                        cust = rng.integers(0, 10001, (n, 2))
                    else:
                        k = max(5, round(math.sqrt(n) * 0.55))
                        centers = rng.integers(700, 9300, (k, 2))
                        pts = centers[rng.integers(k, size=n)] + rng.normal(0, 420, (n, 2))
                        cust = np.clip(np.rint(pts), 0, 10000).astype(int)
                    depot = np.array([[5000, 5000]], dtype=int) if depot_pos == "centre" else np.array([[800, 800]], dtype=int)
                    xy = np.vstack([depot, cust]).tolist()
                    dem = [0] + rng.integers(1, 21, size=n).tolist()
                    # tight -> shorter routes (~6-9 cust/route), loose -> longer routes (~20-35 cust/route)
                    avg_d = float(np.mean(dem[1:]))
                    q = int(round(avg_d * (7.5 if cap_regime == "tight" else 26.0)))
                    q = max(q, max(dem) + 1)
                    panel.append((xy, dem, q, float(seconds)))
                    meta.append({
                        "case_idx": idx,
                        "n": n,
                        "geometry": geom,
                        "depot": depot_pos,
                        "capacity_regime": cap_regime,
                        "capacity": q,
                        "budget_s": float(seconds),
                    })
                    idx += 1
    return panel, meta


def export_cvrp_public_fleet() -> None:
    """Export complete per-instance fleet table (used_k vs ref_k) for all 12 public CVRPLIB instances."""
    pub_dir = V2_BASE / "public_large"
    jobs = FINAL_LOCK["jobs"]
    meta = []
    for nm in fb_fetch.names:
        xy, w, q = fb_data.load(nm)
        rv, rk = fb_data.reference(nm)
        meta.append({"instance": nm, "n": len(xy) - 1, "budget_s": float(jobs[nm]), "ref_cost": float(rv), "ref_k": int(rk)})

    arm_files = [
        ("classic", pub_dir / "cvrp-classic.json"),
        ("direct1", pub_dir / "cvrp-direct1.json"),
        ("direct3", pub_dir / "cvrp-direct3.json"),
        ("cvrp_adaptive_fixed", pub_dir / "cvrp-bilevel_v2.json"),
        ("bilevel_v2_s1", pub_dir / "cvrp-bilevel_v2_s1.json"),
        ("bilevel_v2_s2", pub_dir / "cvrp-bilevel_v2_s2.json"),
        ("bilevel_v2_s3", pub_dir / "cvrp-bilevel_v2_s3.json"),
    ]
    rows_out = []
    for arm, fp in arm_files:
        if not fp.exists():
            continue
        data = read(fp)
        costs = data["costs"]
        raw_rows = data["rows"]
        exact_cnt = 0
        for m, c, rr in zip(meta, costs, raw_rows):
            sol = rr.get("solution") if rr.get("ok") else None
            used_k = len(sol) if sol else None
            eq_k = (used_k == m["ref_k"]) if used_k is not None else False
            if eq_k:
                exact_cnt += 1
            gap = round((float(c) / m["ref_cost"] - 1.0) * 100.0, 4) if c is not None else None
            rows_out.append({
                "arm": arm,
                "instance": m["instance"],
                "n": m["n"],
                "budget_s": m["budget_s"],
                "ref_cost": m["ref_cost"],
                "ref_k": m["ref_k"],
                "cost": c,
                "used_k": used_k,
                "exact_k_match": eq_k,
                "gap_pct": gap,
                "valid": c is not None,
                "elapsed_s": round(float(rr.get("elapsed", rr.get("seconds", 0.0)) or 0.0), 4),
            })
        print(f"[CVRP-PUB-FLEET] {arm:20s} exact_k={exact_cnt}/12", flush=True)

    HANDOFF_DATA.mkdir(parents=True, exist_ok=True)
    with (HANDOFF_DATA / "cvrp_public_fleet_cases.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["arm", "instance", "n", "budget_s", "ref_cost", "ref_k", "cost", "used_k", "exact_k_match", "gap_pct", "valid", "elapsed_s"],
        )
        w.writeheader()
        w.writerows(rows_out)


def _eval_cached_routing(
    task: str,
    arm: str,
    entry: dict,
    panel: list,
    panel_sha: str,
    code_sha: str,
    cache_path: Path,
) -> tuple[list[dict], list[float | None]]:
    entry_sha = _hash_obj(entry)
    if cache_path.exists():
        saved = read(cache_path)
        if (
            saved.get("entry_sha") == entry_sha
            and saved.get("panel_sha") == panel_sha
            and saved.get("code_sha") == code_sha
            and len(saved.get("rows", [])) == len(panel)
        ):
            return saved["rows"], saved["costs"]
    t0 = perf_counter()
    rows = plinux.evaluate(task, entry, panel, seed=141)
    assert len(rows) == len(panel)
    costs = valid(panel, rows)
    # If an entire direct batch crashed inside bwrap (0 valid), retry in smaller chunks of 4 cases for fairness
    if sum(1 for c in costs if c is not None) == 0 and len(panel) > 4:
        chunk_rows = []
        for s in range(0, len(panel), 4):
            sub = panel[s : s + 4]
            chunk_rows.extend(plinux.evaluate(task, entry, sub, seed=141))
        rows = chunk_rows
        costs = valid(panel, rows)
    write(
        cache_path,
        {
            "task": task,
            "arm": arm,
            "entry_sha": entry_sha,
            "panel_sha": panel_sha,
            "code_sha": code_sha,
            "costs": costs,
            "rows": rows,
            "wall_s": round(perf_counter() - t0, 2),
        },
    )
    return rows, costs


def run_fresh_obp(lock: dict, code_sha: str) -> tuple[list[dict], list[dict]]:
    """Run fresh unseen OBP confirmation (seed 73000) & large-scale (seed 74000) + C3 prior attribution + pipe parity."""
    obp_plans = lock["plans"]["obp"]
    # Match exact winning action space of bilevel_v3_s1..s3 (obp__open_aware__none) for true same-structure attribution
    c3_cfg = dict(obp_plans["bilevel_v3_s1"]["config"])
    arms = {
        "best_fit": {"mode": "classic", "method": "best_fit"},
        "first_fit": {"mode": "classic", "method": "first_fit"},
        "harmonic": {"mode": "classic", "method": "harmonic"},
        "direct1": {"mode": "direct", "source": obp_plans["direct1"]["source"]},
        "direct2": {"mode": "direct", "source": obp_plans["direct2"]["source"]},
        "direct3": {"mode": "direct", "source": obp_plans["direct3"]["source"]},
        "obp_c3_prior": {"mode": "bilevel", "config": c3_cfg, "program": THEOREM_C3_OA_PROGRAM},
        "bilevel_v3_s1": {"mode": "bilevel", "config": obp_plans["bilevel_v3_s1"]["config"], "program": obp_plans["bilevel_v3_s1"]["program"]},
        "bilevel_v3_s2": {"mode": "bilevel", "config": obp_plans["bilevel_v3_s2"]["config"], "program": obp_plans["bilevel_v3_s2"]["program"]},
        "bilevel_v3_s3": {"mode": "bilevel", "config": obp_plans["bilevel_v3_s3"]["config"], "program": obp_plans["bilevel_v3_s3"]["program"]},
    }

    all_pairs = {}
    out_dir = FRESH_DIR / "obp"
    out_dir.mkdir(parents=True, exist_ok=True)

    for stage, seed_key in (("confirm", "obp_confirm_32"), ("large_scale", "obp_large_12")):
        sb = int(lock["fresh_confirm_seeds"][seed_key])
        streams = build_obp_panel(stage, seed_base=sb)
        if stage == "large_scale":
            for st in streams:
                st["budget_s"] = 20.0
        panel_sha = _hash_obj([{"id": s["id"], "n": s["n"], "bf_bins": s["bf_bins"], "budget_s": s["budget_s"]} for s in streams])

        arm_bins: dict[str, list[int | None]] = {}
        case_rows = []
        timing_by_arm_size: dict[tuple[str, int], list[float]] = {}

        for arm, entry in arms.items():
            entry_sha = _hash_obj(entry)
            rp = out_dir / f"{stage}-{arm}.json"
            ev = None
            if rp.exists():
                saved = read(rp)
                if saved.get("entry_sha") == entry_sha and saved.get("panel_sha") == panel_sha and saved.get("code_sha") == code_sha and len(saved.get("rows", [])) == len(streams):
                    ev = saved["rows"]
            if ev is None:
                if entry["mode"] == "classic":
                    ev = []
                    for st in streams:
                        assigns, meta = run_classic_obp(st["items"], st["capacity"], entry["method"])
                        v = verify_obp_strict(st["items"], st["capacity"], assigns)
                        timed_ok = float(meta["elapsed_s"]) <= float(st["budget_s"])
                        ev.append({
                            "valid": bool(v["valid"] and timed_ok),
                            "bins_used": v["bins_used"] if (v["valid"] and timed_ok) else None,
                            "elapsed_s": float(meta["elapsed_s"]),
                            "error": v["error"] if not v["valid"] else (None if timed_ok else "timeout"),
                        })
                elif entry["mode"] == "direct":
                    ev = evaluate_obp_linux("direct", streams, source=entry["source"])
                else:
                    ev = evaluate_obp_linux("bilevel", streams, config=entry["config"], program=entry["program"])
                write(rp, {"stage": stage, "arm": arm, "entry_sha": entry_sha, "panel_sha": panel_sha, "code_sha": code_sha, "rows": ev})

            bins = [r["bins_used"] if r.get("valid") else None for r in ev]
            arm_bins[arm] = bins
            ok = sum(1 for b in bins if b is not None)
            ratio = float(np.mean([b / s["bf_bins"] for b, s in zip(bins, streams) if b is not None])) if ok else 9.99
            print(f"[OBP-FRESH-{stage.upper()}] {arm:15s} ok={ok}/{len(streams)} ratio_bf={ratio:.5f}", flush=True)
            for st, r in zip(streams, ev):
                el = round(float(r.get("elapsed_s", 0.0)), 4)
                timing_by_arm_size.setdefault((arm, int(st["n"])), []).append(el)
                case_rows.append({
                    "stage": f"fresh_{stage}",
                    "stream_id": st["id"],
                    "regime": st["regime"],
                    "n": st["n"],
                    "bf_bins": st["bf_bins"],
                    "l1_lb": st["l1_lb"],
                    "arm": arm,
                    "bins_used": r.get("bins_used") if r.get("valid") else None,
                    "ratio_bf": round(r["bins_used"] / st["bf_bins"], 5) if r.get("valid") and r.get("bins_used") else None,
                    "elapsed_s": el,
                    "valid": bool(r.get("valid", False)),
                })

        # Pair comparisons: bilevel_v3_s1..s3 + obp_c3_prior vs refs
        pairs = []
        for a in ("bilevel_v3_s1", "bilevel_v3_s2", "bilevel_v3_s3", "obp_c3_prior"):
            for b in ("best_fit", "first_fit", "harmonic", "direct1", "direct2", "direct3", "obp_c3_prior"):
                if a == b:
                    continue
                st_p = paired_stats(arm_bins[a], arm_bins[b])
                pairs.append({"stage": f"fresh_{stage}", "arm": a, "ref": b, **st_p})
        apply_holm(pairs)
        all_pairs[stage] = pairs

        prefix = "obp_fresh_confirm" if stage == "confirm" else "obp_fresh_large"
        with (HANDOFF_DATA / f"{prefix}_cases.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["stage", "stream_id", "regime", "n", "bf_bins", "l1_lb", "arm", "bins_used", "ratio_bf", "elapsed_s", "valid"])
            w.writeheader()
            w.writerows(case_rows)
        with (HANDOFF_DATA / f"{prefix}_pairs.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["stage", "arm", "ref", "n", "eq_pct", "tot_pct", "w_t_l", "ci_lo", "ci_hi", "p_wilcoxon", "p_holm"], extrasaction="ignore")
            w.writeheader()
            w.writerows(pairs)

        if stage == "large_scale":
            trows = []
            for arm in arms:
                for sz in (10_000, 50_000, 100_000):
                    vals = timing_by_arm_size.get((arm, sz), [])
                    trows.append({
                        "arm": arm,
                        "n": sz,
                        "mean_s": round(float(np.mean(vals)), 4) if vals else None,
                        "max_s": round(float(np.max(vals)), 4) if vals else None,
                        "budget_s": 20.0,
                    })
            with (HANDOFF_DATA / "obp_fresh_large_timing.csv").open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=["arm", "n", "mean_s", "max_s", "budget_s"])
                w.writeheader()
                w.writerows(trows)

        if stage == "confirm":
            # Spot-check 4 fresh unseen streams (1 per regime, first 400 items) via OS pipe vs batch for all 6 real finalists
            pipe_rows = []
            sample_indices = [0, 8, 16, 24]  # 1 per regime
            for arm in ("direct1", "direct2", "direct3", "bilevel_v3_s1", "bilevel_v3_s2", "bilevel_v3_s3"):
                entry = arms[arm]
                matches = 0
                for sidx in sample_indices:
                    st = streams[sidx]
                    sub_items = st["items"][:400]
                    if entry["mode"] == "direct":
                        p_assigns = run_obp_isolated_pipe("direct", sub_items, 1000, source=entry["source"])
                        bres = evaluate_obp_linux("direct", [{"capacity": 1000, "items": sub_items, "budget_s": 5.0}], source=entry["source"])[0]
                    else:
                        p_assigns = run_obp_isolated_pipe("bilevel", sub_items, 1000, config=entry["config"], program=entry["program"])
                        bres = evaluate_obp_linux("bilevel", [{"capacity": 1000, "items": sub_items, "budget_s": 5.0}], config=entry["config"], program=entry["program"])[0]
                    pv = verify_obp_strict(sub_items, 1000, p_assigns)
                    ok_m = bool(pv["valid"] and bres["valid"] and pv["bins_used"] == bres["bins_used"])
                    if ok_m:
                        matches += 1
                    pipe_rows.append({
                        "arm": arm,
                        "stream_id": st["id"],
                        "regime": st["regime"],
                        "pipe_valid": bool(pv["valid"]),
                        "pipe_bins_400": pv["bins_used"],
                        "batch_bins_400": bres.get("bins_used"),
                        "exact_match": ok_m,
                    })
                print(f"[OBP-FRESH-PIPE] {arm:15s} matched={matches}/4", flush=True)
            with (HANDOFF_DATA / "obp_fresh_pipe_parity.csv").open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=["arm", "stream_id", "regime", "pipe_valid", "pipe_bins_400", "batch_bins_400", "exact_match"])
                w.writeheader()
                w.writerows(pipe_rows)

    return all_pairs["confirm"], all_pairs["large_scale"]


def run_fresh_cvrp(lock: dict, code_sha: str) -> list[dict]:
    """Run fresh truly-independent-geometry 32-case CVRP confirm + same-structure compiled-neutral attribution."""
    cvrp_plans = lock["plans"]["cvrp"]
    seed = int(lock["fresh_confirm_seeds"]["cvrp_independent_32"])
    panel, meta = independent_cvrp_confirm(seed)
    panel_sha = _hash_obj({"seed": seed, "meta": meta})

    arms = {
        "classic": cvrp_plans["classic"],
        "direct1": cvrp_plans["direct1"],
        "direct3": cvrp_plans["direct3"],
        "cvrp_compiled_neutral": {
            "engine": "bilevel_v2",
            "spec": {"mode": "classic_compiled", "pulse": False, "use_finish": False, "long_route_adapt": False},
        },
        "cvrp_adaptive_fixed": cvrp_plans["cvrp_adaptive_fixed"],
        "bilevel_v2_s1": cvrp_plans["bilevel_v2_s1"],
        "bilevel_v2_s2": cvrp_plans["bilevel_v2_s2"],
        "bilevel_v2_s3": cvrp_plans["bilevel_v2_s3"],
    }

    out_dir = FRESH_DIR / "cvrp"
    out_dir.mkdir(parents=True, exist_ok=True)
    arm_costs: dict[str, list[float | None]] = {}
    case_rows = []
    for arm, entry in arms.items():
        rows, costs = _eval_cached_routing("cvrp", arm, entry, panel, panel_sha, code_sha, out_dir / f"cvrp-{arm}.json")
        arm_costs[arm] = costs
        ok = sum(1 for c in costs if c is not None)
        print(f"[CVRP-FRESH-32] {arm:22s} ok={ok}/{len(panel)}", flush=True)
        for m, c, rr in zip(meta, costs, rows):
            sol = rr.get("solution") if rr.get("ok") else None
            case_rows.append({
                **m,
                "arm": arm,
                "cost": c,
                "used_k": len(sol) if sol else None,
                "rounds": rr.get("rounds"),
                "elapsed_s": round(float(rr.get("elapsed", rr.get("seconds", 0.0)) or 0.0), 4),
                "valid": c is not None,
            })

    pairs = []
    for a in ("bilevel_v2_s1", "bilevel_v2_s2", "bilevel_v2_s3", "cvrp_adaptive_fixed", "cvrp_compiled_neutral"):
        for b in ("classic", "direct1", "direct3", "cvrp_compiled_neutral", "cvrp_adaptive_fixed"):
            if a == b:
                continue
            st_p = paired_stats(arm_costs[a], arm_costs[b])
            pairs.append({"task": "cvrp_fresh_32", "arm": a, "ref": b, **st_p})
    apply_holm(pairs)

    with (HANDOFF_DATA / "cvrp_fresh_confirm_cases.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["case_idx", "n", "geometry", "depot", "capacity_regime", "capacity", "budget_s", "arm", "cost", "used_k", "rounds", "elapsed_s", "valid"],
        )
        w.writeheader()
        w.writerows(case_rows)
    with (HANDOFF_DATA / "cvrp_fresh_confirm_pairs.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["task", "arm", "ref", "n", "eq_pct", "tot_pct", "w_t_l", "ci_lo", "ci_hi", "p_wilcoxon", "p_holm"], extrasaction="ignore")
        w.writeheader()
        w.writerows(pairs)
    return pairs


def run_fresh_tsp(lock: dict, code_sha: str) -> list[dict]:
    """Run fresh unseen 24-case TSP confirm + exact same-structure rule attribution (std_kick vs neutral_guided vs b2_guided vs evolved)."""
    tsp_plans = lock["plans"]["tsp"]
    seed = int(lock["fresh_confirm_seeds"]["tsp_independent_24"])
    panel = balanced_tsp_confirm(seed)
    meta = []
    for idx, c in enumerate(panel):
        meta.append({
            "case_idx": idx,
            "n": len(c[0]),
            "geometry": "uniform" if idx % 2 == 0 else "clustered",
            "budget_s": float(c[-1]),
        })
    panel_sha = _hash_obj({"seed": seed, "meta": meta})

    # Inspect the winning slots of bilevel_v2_s1 to guarantee exact same-structure attribution
    s1_slots = dict(tsp_plans["bilevel_v2_s1"]["config"]["slots"])
    base_std_slots = dict(s1_slots)
    base_std_slots["perturbation"] = "standard_kick"
    base_guided_slots = dict(s1_slots)
    base_guided_slots["perturbation"] = "guided_kick"

    arms = {
        "classic": tsp_plans["classic"],
        "direct1": tsp_plans["direct1"],
        "direct2": tsp_plans["direct2"],
        "direct3": tsp_plans["direct3"],
        "tsp_same_struct_std_kick": {
            "engine": "bilevel_v2",
            "config": TspV2Config(base_std_slots).to_dict(),
            "program": NEUTRAL_TSP_PROGRAM,
        },
        "tsp_same_struct_neutral_guided": {
            "engine": "bilevel_v2",
            "config": TspV2Config(base_guided_slots).to_dict(),
            "program": NEUTRAL_TSP_PROGRAM,
        },
        "tsp_same_struct_b2_guided": {
            "engine": "bilevel_v2",
            "config": TspV2Config(base_guided_slots).to_dict(),
            "program": THEOREM_B2_TSP_PROGRAM,
        },
        "bilevel_v2_s1": tsp_plans["bilevel_v2_s1"],
        "bilevel_v2_s2": tsp_plans["bilevel_v2_s2"],
        "bilevel_v2_s3": tsp_plans["bilevel_v2_s3"],
    }

    out_dir = FRESH_DIR / "tsp"
    out_dir.mkdir(parents=True, exist_ok=True)
    arm_costs: dict[str, list[float | None]] = {}
    case_rows = []
    for arm, entry in arms.items():
        rows, costs = _eval_cached_routing("tsp", arm, entry, panel, panel_sha, code_sha, out_dir / f"tsp-{arm}.json")
        arm_costs[arm] = costs
        ok = sum(1 for c in costs if c is not None)
        print(f"[TSP-FRESH-24] {arm:30s} ok={ok}/{len(panel)}", flush=True)
        for m, c, rr in zip(meta, costs, rows):
            case_rows.append({
                **m,
                "arm": arm,
                "cost": c,
                "rounds": rr.get("rounds"),
                "elapsed_s": round(float(rr.get("elapsed", rr.get("seconds", 0.0)) or 0.0), 4),
                "valid": c is not None,
            })

    pairs = []
    for a in ("bilevel_v2_s1", "bilevel_v2_s2", "bilevel_v2_s3", "tsp_same_struct_b2_guided", "tsp_same_struct_neutral_guided", "tsp_same_struct_std_kick"):
        for b in ("classic", "direct1", "direct2", "direct3", "tsp_same_struct_std_kick", "tsp_same_struct_neutral_guided", "tsp_same_struct_b2_guided"):
            if a == b:
                continue
            st_p = paired_stats(arm_costs[a], arm_costs[b])
            pairs.append({"task": "tsp_fresh_24", "arm": a, "ref": b, **st_p})
    apply_holm(pairs)

    with (HANDOFF_DATA / "tsp_fresh_confirm_cases.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["case_idx", "n", "geometry", "budget_s", "arm", "cost", "rounds", "elapsed_s", "valid"])
        w.writeheader()
        w.writerows(case_rows)
    with (HANDOFF_DATA / "tsp_fresh_confirm_pairs.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["task", "arm", "ref", "n", "eq_pct", "tot_pct", "w_t_l", "ci_lo", "ci_hi", "p_wilcoxon", "p_holm"], extrasaction="ignore")
        w.writeheader()
        w.writerows(pairs)
    return pairs


def _compute_global_holm(rows_48: list[dict]) -> dict[str, Any]:
    """Compute both 48-family unified Holm and conservative 54-family Holm (6 missing imputed p=1.0)."""
    assert len(rows_48) == 48, f"expected 48 estimable direct rows, got {len(rows_48)}"
    # 48-family Holm
    f48 = [dict(r) for r in rows_48]
    apply_holm(f48)
    max_p48 = max(float(r["p_holm"]) for r in f48)
    sig_48 = sum(1 for r in f48 if float(r["p_holm"]) < 0.05)

    # Conservative 54-family Holm (6 missing CVRP direct2 rows with p=1.0)
    f54 = [dict(r) for r in rows_48] + [{"panel": "missing_cvrp_direct2", "arm": f"missing_{i}", "ref": "direct2", "p_wilcoxon": 1.0} for i in range(6)]
    apply_holm(f54)
    est_54 = f54[:48]
    max_p54 = max(float(r["p_holm"]) for r in est_54)
    sig_54 = sum(1 for r in est_54 if float(r["p_holm"]) < 0.05)

    pos_ci = sum(1 for r in rows_48 if r.get("ci_lo") is not None and float(r["ci_lo"]) > 0.0)
    return {
        "planned_total": 54,
        "estimable_total": 48,
        "missing_total": 6,
        "ci_lo_gt_0_count": pos_ci,
        "holm_48_sig_lt_005": sig_48,
        "holm_48_max_p": round(max_p48, 8),
        "holm_54_conservative_sig_lt_005": sig_54,
        "holm_54_conservative_max_p": round(max_p54, 8),
        "rows_48": f48,
    }


def _load_csv_rows(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def compute_both_global_holm(
    cvrp_fresh_pairs: list[dict],
    tsp_fresh_pairs: list[dict],
    obp_fresh_conf_pairs: list[dict],
    obp_fresh_large_pairs: list[dict],
) -> None:
    """Compute global 48-vs-54 Holm families for BOTH original 6 panels and fresh unseen 6 panels."""
    def _direct_only(rows: list[dict], panel_name: str, arm_prefix: str) -> list[dict]:
        out = []
        for r in rows:
            if str(r["arm"]).startswith(arm_prefix) and str(r["ref"]) in ("direct1", "direct2", "direct3"):
                out.append({
                    "panel": panel_name,
                    "arm": r["arm"],
                    "ref": r["ref"],
                    "eq_pct": float(r["eq_pct"]),
                    "tot_pct": float(r["tot_pct"]),
                    "w_t_l": r["w_t_l"],
                    "ci_lo": float(r["ci_lo"]),
                    "ci_hi": float(r["ci_hi"]),
                    "p_wilcoxon": float(r["p_wilcoxon"]),
                })
        return out

    # 1. Original 6 panels (from handoff data CSVs)
    orig_48 = (
        _direct_only(_load_csv_rows(HANDOFF_DATA / "cvrp_3seeds_confirm_pairs.csv"), "orig_cvrp_confirm_32", "bilevel_v2_s")
        + _direct_only(_load_csv_rows(HANDOFF_DATA / "cvrp_3seeds_public_pairs.csv"), "orig_cvrp_public_12", "bilevel_v2_s")
        + _direct_only([r for r in _load_csv_rows(HANDOFF_DATA / "routing_confirm_pairs.csv") if r["task"] == "tsp"], "orig_tsp_confirm_24", "bilevel_v2_s")
        + _direct_only(_load_csv_rows(HANDOFF_DATA / "tsplib12_public_pairs.csv"), "orig_tsp_public_12", "bilevel_v2_s")
        + _direct_only(_load_csv_rows(HANDOFF_DATA / "obp_v3_confirm_pairs.csv"), "orig_obp_confirm_32", "bilevel_v3_s")
        + _direct_only(_load_csv_rows(HANDOFF_DATA / "obp_v3_large_scale_pairs.csv"), "orig_obp_large_12", "bilevel_v3_s")
    )

    # 2. Fresh unseen 6 panels (fresh CVRP 32 + public CVRP 12 + fresh TSP 24 + public TSP 12 + fresh OBP 32 + fresh OBP 12)
    fresh_48 = (
        _direct_only(cvrp_fresh_pairs, "fresh_cvrp_indep_32", "bilevel_v2_s")
        + _direct_only(_load_csv_rows(HANDOFF_DATA / "cvrp_3seeds_public_pairs.csv"), "public_cvrp_12", "bilevel_v2_s")
        + _direct_only(tsp_fresh_pairs, "fresh_tsp_24", "bilevel_v2_s")
        + _direct_only(_load_csv_rows(HANDOFF_DATA / "tsplib12_public_pairs.csv"), "public_tsp_12", "bilevel_v2_s")
        + _direct_only(obp_fresh_conf_pairs, "fresh_obp_confirm_32", "bilevel_v3_s")
        + _direct_only(obp_fresh_large_pairs, "fresh_obp_large_12", "bilevel_v3_s")
    )

    summary = {
        "original_6_panels": _compute_global_holm(orig_48),
        "fresh_unseen_6_panels": _compute_global_holm(fresh_48),
    }
    write(HANDOFF_DATA / "global_holm_48_vs_54.json", summary)
    for k, v in summary.items():
        print(
            f"[GLOBAL-HOLM] {k:22s} est={v['estimable_total']}/{v['planned_total']} "
            f"CI>0={v['ci_lo_gt_0_count']}/48 "
            f"Holm48_sig={v['holm_48_sig_lt_005']}/48 (max_p={v['holm_48_max_p']}) "
            f"Holm54_cons_sig={v['holm_54_conservative_sig_lt_005']}/48 (max_p={v['holm_54_conservative_max_p']})",
            flush=True,
        )


def main() -> None:
    lock_path = AUDIT_DIR / "final_release_lock.json"
    if not lock_path.exists():
        raise FileNotFoundError(f"Missing immutable release lock: {lock_path}")
    lock = read(lock_path)
    lock_sha = hashlib.sha256(lock_path.read_bytes()).hexdigest()
    code_sha = _code_bundle_sha()
    print(f"[FRESH-CONFIRM] lock_sha={lock_sha[:16]} code_sha={code_sha[:16]}", flush=True)

    plinux.BASE = V2_BASE
    plinux.stage()

    export_cvrp_public_fleet()
    obp_conf_pairs, obp_large_pairs = run_fresh_obp(lock, code_sha)
    cvrp_fresh_pairs = run_fresh_cvrp(lock, code_sha)
    tsp_fresh_pairs = run_fresh_tsp(lock, code_sha)
    compute_both_global_holm(cvrp_fresh_pairs, tsp_fresh_pairs, obp_conf_pairs, obp_large_pairs)
    print("[FRESH-CONFIRM] ALL COMPLETED.", flush=True)


def finalize_cached_and_holm() -> None:
    """Re-export routing elapsed_s from caches, fix OBP c3_prior same-structure config (open_aware__none), and recompute Holm."""
    lock_path = AUDIT_DIR / "final_release_lock.json"
    lock = read(lock_path)
    plinux.BASE = V2_BASE
    plinux.stage()

    # 0. Re-export CVRP public fleet with true elapsed_s
    export_cvrp_public_fleet()

    # 0b. Re-export CVRP fresh 32 cases with true elapsed_s
    cvrp_seed = int(lock["fresh_confirm_seeds"]["cvrp_independent_32"])
    _, cvrp_meta = independent_cvrp_confirm(cvrp_seed)
    cvrp_arms = [
        "classic", "direct1", "direct3", "cvrp_compiled_neutral",
        "cvrp_adaptive_fixed", "bilevel_v2_s1", "bilevel_v2_s2", "bilevel_v2_s3",
    ]
    cvrp_case_rows = []
    for arm in cvrp_arms:
        saved = read(FRESH_DIR / "cvrp" / f"cvrp-{arm}.json")
        for m, c, rr in zip(cvrp_meta, saved["costs"], saved["rows"]):
            sol = rr.get("solution") if rr.get("ok") else None
            cvrp_case_rows.append({
                **m,
                "arm": arm,
                "cost": c,
                "used_k": len(sol) if sol else None,
                "rounds": rr.get("rounds"),
                "elapsed_s": round(float(rr.get("elapsed", rr.get("seconds", 0.0)) or 0.0), 4),
                "valid": c is not None,
            })
    with (HANDOFF_DATA / "cvrp_fresh_confirm_cases.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["case_idx", "n", "geometry", "depot", "capacity_regime", "capacity", "budget_s", "arm", "cost", "used_k", "rounds", "elapsed_s", "valid"],
        )
        w.writeheader()
        w.writerows(cvrp_case_rows)

    # 0c. Re-evaluate ONLY obp_c3_prior with exact same action space as bilevel_v3_s1..s3 (obp__open_aware__none)
    obp_plans = lock["plans"]["obp"]
    c3_cfg = dict(obp_plans["bilevel_v3_s1"]["config"])
    obp_arms_order = ["best_fit", "first_fit", "harmonic", "direct1", "direct2", "direct3", "obp_c3_prior", "bilevel_v3_s1", "bilevel_v3_s2", "bilevel_v3_s3"]
    obp_out = FRESH_DIR / "obp"
    obp_pairs_map = {}
    for stage, seed_key in (("confirm", "obp_confirm_32"), ("large_scale", "obp_large_12")):
        sb = int(lock["fresh_confirm_seeds"][seed_key])
        streams = build_obp_panel(stage, seed_base=sb)
        if stage == "large_scale":
            for st in streams:
                st["budget_s"] = 20.0
        # Re-run obp_c3_prior with exact matched config
        c3_entry = {"mode": "bilevel", "config": c3_cfg, "program": THEOREM_C3_OA_PROGRAM}
        c3_sha = _hash_obj(c3_entry)
        c3_rp = obp_out / f"{stage}-obp_c3_prior.json"
        c3_ev = evaluate_obp_linux("bilevel", streams, config=c3_cfg, program=THEOREM_C3_OA_PROGRAM)
        write(c3_rp, {"stage": stage, "arm": "obp_c3_prior", "entry_sha": c3_sha, "config_id": c3_cfg.get("config_id"), "rows": c3_ev})
        c3_ratio = float(np.mean([r["bins_used"] / s["bf_bins"] for r, s in zip(c3_ev, streams) if r.get("valid")]))
        print(f"[OBP-FIX-C3-{stage.upper()}] config={c3_cfg.get('config_id')} ratio_bf={c3_ratio:.5f}", flush=True)

        arm_bins: dict[str, list[int | None]] = {}
        case_rows = []
        timing_by_arm_size: dict[tuple[str, int], list[float]] = {}
        for arm in obp_arms_order:
            ev = read(obp_out / f"{stage}-{arm}.json")["rows"]
            arm_bins[arm] = [r["bins_used"] if r.get("valid") else None for r in ev]
            for st, r in zip(streams, ev):
                el = round(float(r.get("elapsed_s", 0.0)), 4)
                timing_by_arm_size.setdefault((arm, int(st["n"])), []).append(el)
                case_rows.append({
                    "stage": f"fresh_{stage}", "stream_id": st["id"], "regime": st["regime"], "n": st["n"],
                    "bf_bins": st["bf_bins"], "l1_lb": st["l1_lb"], "arm": arm,
                    "bins_used": r.get("bins_used") if r.get("valid") else None,
                    "ratio_bf": round(r["bins_used"] / st["bf_bins"], 5) if r.get("valid") and r.get("bins_used") else None,
                    "elapsed_s": el, "valid": bool(r.get("valid", False)),
                })
        pairs = []
        for a in ("bilevel_v3_s1", "bilevel_v3_s2", "bilevel_v3_s3", "obp_c3_prior"):
            for b in ("best_fit", "first_fit", "harmonic", "direct1", "direct2", "direct3", "obp_c3_prior"):
                if a == b:
                    continue
                pairs.append({"stage": f"fresh_{stage}", "arm": a, "ref": b, **paired_stats(arm_bins[a], arm_bins[b])})
        apply_holm(pairs)
        obp_pairs_map[stage] = pairs
        prefix = "obp_fresh_confirm" if stage == "confirm" else "obp_fresh_large"
        with (HANDOFF_DATA / f"{prefix}_cases.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["stage", "stream_id", "regime", "n", "bf_bins", "l1_lb", "arm", "bins_used", "ratio_bf", "elapsed_s", "valid"])
            w.writeheader()
            w.writerows(case_rows)
        with (HANDOFF_DATA / f"{prefix}_pairs.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["stage", "arm", "ref", "n", "eq_pct", "tot_pct", "w_t_l", "ci_lo", "ci_hi", "p_wilcoxon", "p_holm"], extrasaction="ignore")
            w.writeheader()
            w.writerows(pairs)
        if stage == "large_scale":
            trows = []
            for arm in obp_arms_order:
                for sz in (10_000, 50_000, 100_000):
                    vals = timing_by_arm_size.get((arm, sz), [])
                    trows.append({"arm": arm, "n": sz, "mean_s": round(float(np.mean(vals)), 4) if vals else None, "max_s": round(float(np.max(vals)), 4) if vals else None, "budget_s": 20.0})
            with (HANDOFF_DATA / "obp_fresh_large_timing.csv").open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=["arm", "n", "mean_s", "max_s", "budget_s"])
                w.writeheader()
                w.writerows(trows)

    # 1. Re-check tsp-direct1 in 4-case chunks if needed
    tsp_seed = int(lock["fresh_confirm_seeds"]["tsp_independent_24"])
    tsp_panel = balanced_tsp_confirm(tsp_seed)
    tsp_meta = [
        {"case_idx": i, "n": len(c[0]), "geometry": "uniform" if i % 2 == 0 else "clustered", "budget_s": float(c[-1])}
        for i, c in enumerate(tsp_panel)
    ]
    tsp_dir = FRESH_DIR / "tsp"
    d1_path = tsp_dir / "tsp-direct1.json"
    d1_saved = read(d1_path)
    if sum(1 for c in d1_saved["costs"] if c is not None) == 0:
        entry = lock["plans"]["tsp"]["direct1"]
        chunk_rows = []
        for s in range(0, len(tsp_panel), 4):
            sub = tsp_panel[s : s + 4]
            chunk_rows.extend(plinux.evaluate("tsp", entry, sub, seed=141))
        costs = valid(tsp_panel, chunk_rows)
        d1_saved["rows"] = chunk_rows
        d1_saved["costs"] = costs
        write(d1_path, d1_saved)
        print(f"[TSP-FRESH-24-FIX] direct1 chunked ok={sum(1 for c in costs if c is not None)}/{len(tsp_panel)}", flush=True)

    # Rebuild tsp_fresh_confirm_cases.csv and tsp_fresh_confirm_pairs.csv from caches
    tsp_arms = [
        "classic", "direct1", "direct2", "direct3",
        "tsp_same_struct_std_kick", "tsp_same_struct_neutral_guided", "tsp_same_struct_b2_guided",
        "bilevel_v2_s1", "bilevel_v2_s2", "bilevel_v2_s3",
    ]
    arm_costs = {}
    case_rows = []
    for arm in tsp_arms:
        saved = read(tsp_dir / f"tsp-{arm}.json")
        arm_costs[arm] = saved["costs"]
        for m, c, rr in zip(tsp_meta, saved["costs"], saved["rows"]):
            case_rows.append({**m, "arm": arm, "cost": c, "rounds": rr.get("rounds"), "elapsed_s": round(float(rr.get("elapsed", rr.get("seconds", 0.0)) or 0.0), 4), "valid": c is not None})
    tsp_pairs = []
    for a in ("bilevel_v2_s1", "bilevel_v2_s2", "bilevel_v2_s3", "tsp_same_struct_b2_guided", "tsp_same_struct_neutral_guided", "tsp_same_struct_std_kick"):
        for b in ("classic", "direct1", "direct2", "direct3", "tsp_same_struct_std_kick", "tsp_same_struct_neutral_guided", "tsp_same_struct_b2_guided"):
            if a == b:
                continue
            tsp_pairs.append({"task": "tsp_fresh_24", "arm": a, "ref": b, **paired_stats(arm_costs[a], arm_costs[b])})
    apply_holm(tsp_pairs)
    with (HANDOFF_DATA / "tsp_fresh_confirm_cases.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["case_idx", "n", "geometry", "budget_s", "arm", "cost", "rounds", "elapsed_s", "valid"])
        w.writeheader()
        w.writerows(case_rows)
    with (HANDOFF_DATA / "tsp_fresh_confirm_pairs.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["task", "arm", "ref", "n", "eq_pct", "tot_pct", "w_t_l", "ci_lo", "ci_hi", "p_wilcoxon", "p_holm"], extrasaction="ignore")
        w.writeheader()
        w.writerows(tsp_pairs)

    cvrp_pairs = _load_csv_rows(HANDOFF_DATA / "cvrp_fresh_confirm_pairs.csv")
    obp_conf_pairs = _load_csv_rows(HANDOFF_DATA / "obp_fresh_confirm_pairs.csv")
    obp_large_pairs = _load_csv_rows(HANDOFF_DATA / "obp_fresh_large_pairs.csv")
    compute_both_global_holm(cvrp_pairs, tsp_pairs, obp_conf_pairs, obp_large_pairs)
    print("[FRESH-CONFIRM-FINALIZE] DONE.", flush=True)


if __name__ == "__main__":
    import sys
    if "--finalize-only" in sys.argv:
        finalize_cached_and_holm()
    else:
        main()
