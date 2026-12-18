"""Immutable final release manifest, trajectory decomposition, and 6-finalist OS-pipe OBP audit."""
from __future__ import annotations

import csv
import hashlib
import json
import time
from pathlib import Path
from typing import Any

from agent_skill_loop.interface_design import obp_v2 as obp
from bilevel_v2.obp_fast import run_obp_bucketed, verify_obp_strict
from bilevel_v2.obp_paired import (
    OBP_SLATE_BY_ID,
    THEOREM_C3_OA_PROGRAM,
    generate_obp_stream,
    run_obp_isolated_pipe,
    verify_obp_multi_prefix_causality,
)
from decision.data import frozen
from paired import linux as plinux
from paired.protocol import BASE as OLD_BASE, ROOT, SEEDS, read, write

V2_BASE = ROOT.parent / "bilevel-v2-evidence"
DATA_DIR = ROOT / "docs/bilevel-v2-handoff/data"
FINAL_DIR = V2_BASE / "final_audit_v3"


def _sha_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _sha_obj(obj: Any) -> str:
    return _sha_bytes(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def build_immutable_release_manifest() -> dict:
    """Freeze a complete, self-contained release manifest covering ALL CVRP/TSP/OBP arms BEFORE fresh confirmation."""
    FINAL_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = FINAL_DIR / "final_release_lock.json"
    if lock_path.exists():
        return read(lock_path)

    cvrp_frz = frozen("cvrp")
    tsp_frz = frozen("tsp")
    old_lock = read(V2_BASE / "lock.json")

    cvrp_seeds = {}
    cvrp_provenance = {}
    for i, sd in enumerate(SEEDS, 1):
        wf = V2_BASE / f"cvrp-bilevel-v2-{sd}" / "winner.json"
        w = read(wf)["winner"]
        cvrp_seeds[f"bilevel_v2_s{i}"] = w["entry"]
        cvrp_provenance[f"bilevel_v2_s{i}"] = {
            "seed": sd, "attempt": w.get("attempt"), "config_id": w.get("config_id"),
            "origin": "model_evolved" if w.get("attempt", 0) > 0 else "analytical_prior",
            "dev_score": w.get("dev_score"), "select_score": w.get("select_score"),
            "entry_sha256": _sha_obj(w["entry"]),
        }

    tsp_seeds = {}
    tsp_provenance = {}
    for i, sd in enumerate(SEEDS, 1):
        wf = V2_BASE / f"tsp-bilevel-v2-{sd}" / "winner.json"
        w = read(wf)["winner"]
        tsp_seeds[f"bilevel_v2_s{i}"] = w["entry"]
        tsp_provenance[f"bilevel_v2_s{i}"] = {
            "seed": sd, "attempt": w.get("attempt"), "config_id": w.get("config_id"),
            "source_tag": w.get("source"),
            "origin": "model_evolved" if w.get("attempt", 0) > 0 else "phase0_prior",
            "dev_score": w.get("dev_score"), "select_score": w.get("select_score"),
            "entry_sha256": _sha_obj(w["entry"]),
        }

    obp_direct = {}
    obp_v3 = {}
    obp_provenance = {}
    for i, sd in enumerate(SEEDS, 1):
        wd = read(V2_BASE / f"obp-direct-{sd}" / "winner.json")["winner"]
        obp_direct[f"direct{i}"] = wd["entry"]
        obp_provenance[f"direct{i}"] = {
            "seed": sd, "attempt": wd.get("attempt"), "origin": "direct_llm",
            "dev_score": wd.get("dev_score"), "select_score": wd.get("select_score"),
            "entry_sha256": _sha_obj(wd["entry"]),
        }
        wb = read(V2_BASE / f"obp-bilevel_v3-{sd}" / "winner.json")["winner"]
        obp_v3[f"bilevel_v3_s{i}"] = wb["entry"]
        obp_provenance[f"bilevel_v3_s{i}"] = {
            "seed": sd, "attempt": wb.get("attempt"), "config_id": wb.get("config_id"),
            "origin": "model_evolved" if wb.get("attempt", 0) > 0 else "theorem_c3_prior",
            "dev_score": wb.get("dev_score"), "select_score": wb.get("select_score"),
            "entry_sha256": _sha_obj(wb["entry"]),
        }

    code_files = sorted(set(
        list((ROOT / "bilevel_v2").glob("*.py"))
        + list((ROOT / "decision").glob("*.py"))
        + list((ROOT / "paired").glob("*.py"))
    ))
    code_hashes = {str(p.relative_to(ROOT).as_posix()): _sha_bytes(p.read_bytes()) for p in code_files}

    manifest = {
        "schema_version": "final_audit_v3",
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "fresh_confirm_seeds": {
            "cvrp_independent_32": 202612191,
            "tsp_independent_24": 202612192,
            "obp_confirm_32": 73000,
            "obp_large_12": 74000,
        },
        "pre_registered_direct_families": {
            "planned_total": 54,
            "estimable_total": 48,
            "missing_total": 6,
            "missing_reason": "cvrp-direct-202612142 failed to produce a valid solver within 100 calls (99/100 output truncations)",
        },
        "plans": {
            "cvrp": {
                "classic": cvrp_frz["classic"],
                "direct1": cvrp_frz["direct1"],
                "direct2": None,
                "direct3": cvrp_frz["direct3"],
                "cvrp_adaptive_fixed": old_lock["plans"]["cvrp"]["bilevel_v2"],
                **cvrp_seeds,
            },
            "tsp": {
                "classic": tsp_frz["classic"],
                "direct1": tsp_frz["direct1"],
                "direct2": tsp_frz["direct2"],
                "direct3": tsp_frz["direct3"],
                **tsp_seeds,
            },
            "obp": {
                "best_fit": {"mode": "classic", "method": "best_fit"},
                "first_fit": {"mode": "classic", "method": "first_fit"},
                "harmonic": {"mode": "classic", "method": "harmonic"},
                "obp_c3_prior": {"mode": "bilevel", "config": OBP_SLATE_BY_ID["obp__open_aware__none"], "program": THEOREM_C3_OA_PROGRAM},
                **obp_direct,
                **obp_v3,
            },
        },
        "provenance": {
            "cvrp": cvrp_provenance,
            "tsp": tsp_provenance,
            "obp": obp_provenance,
        },
        "code_sha256": code_hashes,
    }
    write(lock_path, manifest)
    lock_sha = _sha_bytes(lock_path.read_bytes())
    print(f"[RELEASE-LOCK] Created {lock_path} sha256={lock_sha}", flush=True)
    # Save compact provenance table to handoff data dir
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    write(DATA_DIR / "final_release_provenance.json", {
        "lock_sha256": lock_sha,
        "fresh_confirm_seeds": manifest["fresh_confirm_seeds"],
        "pre_registered_direct_families": manifest["pre_registered_direct_families"],
        "provenance": manifest["provenance"],
        "code_sha256": code_hashes,
    })
    return manifest


def decompose_trajectories() -> list[dict]:
    """Decompose every LLM search trajectory into exact fine-grained counts (no conflation of outer probes/partial passes)."""
    rows = []

    def _tok_stats(folder: Path):
        in_t = out_t = trunc = 0
        for rp in folder.glob("*-response.txt"):
            try:
                body = json.loads(rp.read_text(encoding="utf-8"))
                u = body.get("usage") or {}
                in_t += int(u.get("prompt_tokens") or 0)
                out_t += int(u.get("completion_tokens") or 0)
                ch = (body.get("choices") or [{}])[0]
                if ch.get("finish_reason") == "length":
                    trunc += 1
            except Exception:
                pass
        return in_t, out_t, trunc

    # Bilevel trajectories
    for task, arm_label, prefix, base_dir, n_dev_cases in [
        ("cvrp", "CVRP_bilevel_v2", "cvrp-bilevel-v2", V2_BASE, 4),
        ("tsp", "TSP_bilevel_v2", "tsp-bilevel-v2", V2_BASE, 4),
        ("obp", "OBP_bilevel_v3", "obp-bilevel_v3", V2_BASE, 8),
    ]:
        agg = dict(
            task=task, arm=arm_label, total_requests=0, inner_requests=0, outer_requests=0,
            outer_accepted=0, inner_syntax_valid=0, inner_full_feasible=0, inner_partial_only=0,
            inner_dup_source=0, inner_dup_behavior=0, inner_novel_behavior=0,
            inner_strict_refresh=0, inner_failed=0, truncated=0, input_tokens=0, output_tokens=0,
        )
        for sd in SEEDS:
            fld = base_dir / f"{prefix}-{sd}"
            st = read(fld / "state.json")
            itok, otok, tr = _tok_stats(fld)
            agg["input_tokens"] += itok
            agg["output_tokens"] += otok
            agg["truncated"] += tr
            # Map archive entries by attempt
            arch_by_att = {int(e.get("attempt", -1)): e for e in st.get("archive", []) if int(e.get("attempt", 0)) > 0}
            # Initial best from Phase 0
            p0 = [e["metrics"]["score"] for e in st.get("archive", []) if int(e.get("attempt", 0)) == 0]
            best_so_far = min(p0) if p0 else float("inf")
            seen_beh = {e.get("behavior_sig") for e in st.get("archive", []) if int(e.get("attempt", 0)) == 0}

            for h in st.get("history", []):
                agg["total_requests"] += 1
                purp = h.get("purpose", "inner")
                status = str(h.get("status", ""))
                att = int(h.get("attempt", -1))
                if purp == "outer":
                    agg["outer_requests"] += 1
                    if status == "switched":
                        agg["outer_accepted"] += 1
                    continue
                agg["inner_requests"] += 1
                if status == "duplicate_source":
                    agg["inner_dup_source"] += 1
                elif status.startswith("ok"):
                    agg["inner_syntax_valid"] += 1
                    e = arch_by_att.get(att)
                    if e is not None:
                        m = e["metrics"]
                        comp = int(m.get("completed", 0))
                        if comp == n_dev_cases:
                            agg["inner_full_feasible"] += 1
                        else:
                            agg["inner_partial_only"] += 1
                        sig = e.get("behavior_sig")
                        if sig in seen_beh:
                            agg["inner_dup_behavior"] += 1
                        else:
                            agg["inner_novel_behavior"] += 1
                            seen_beh.add(sig)
                        sc = float(m["score"])
                        if sc < best_so_far - 1e-12:
                            agg["inner_strict_refresh"] += 1
                            best_so_far = sc
                else:
                    agg["inner_failed"] += 1
        rows.append(agg)

    # Direct trajectories
    for task, arm_label, prefix, base_dir, fname, n_dev_cases in [
        ("cvrp", "CVRP_direct", "cvrp-direct", OLD_BASE, "direct.json", 4),
        ("tsp", "TSP_direct", "tsp-direct", OLD_BASE, "direct.json", 4),
        ("obp", "OBP_direct", "obp-direct", V2_BASE, "state.json", 8),
    ]:
        agg = dict(
            task=task, arm=arm_label, total_requests=0, inner_requests=0, outer_requests=0,
            outer_accepted=0, inner_syntax_valid=0, inner_full_feasible=0, inner_partial_only=0,
            inner_dup_source=0, inner_dup_behavior=0, inner_novel_behavior=0,
            inner_strict_refresh=0, inner_failed=0, truncated=0, input_tokens=0, output_tokens=0,
        )
        for sd in SEEDS:
            fld = base_dir / f"{prefix}-{sd}"
            st = read(fld / fname)
            itok, otok, tr = _tok_stats(fld)
            agg["input_tokens"] += itok
            agg["output_tokens"] += otok
            agg["truncated"] += tr
            best_so_far = float("inf")
            for h in st.get("history", []):
                agg["total_requests"] += 1
                agg["inner_requests"] += 1
                status = str(h.get("status", ""))
                if status == "duplicate_source":
                    agg["inner_dup_source"] += 1
                elif status == "ok":
                    agg["inner_syntax_valid"] += 1
                    comp = int(h.get("completed", 0))
                    if comp == n_dev_cases:
                        agg["inner_full_feasible"] += 1
                    else:
                        agg["inner_partial_only"] += 1
                    sc = h.get("score")
                    if sc is not None and float(sc) < best_so_far - 1e-12:
                        agg["inner_strict_refresh"] += 1
                        best_so_far = float(sc)
                else:
                    agg["inner_failed"] += 1
        rows.append(agg)

    write(DATA_DIR / "trajectory_decomposition.json", rows)
    with (DATA_DIR / "trajectory_decomposition.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return rows


def run_obp_6_finalists_pipe_audit() -> list[dict]:
    """Run true two-process OS-pipe causality + batch-parity audit on ALL 6 real OBP finalists."""
    plinux.BASE = V2_BASE
    plinux.stage()
    audit_path = DATA_DIR / "obp_pipe_audit.json"

    # Fresh unseen test stream (400 items) to verify exact bin parity between pipe and batch + timing separation
    stream_parity = generate_obp_stream("triplet_hard", 400, 1000, 88101)
    rows = []
    for arm_dir, mode, label_prefix in (("obp-direct", "direct", "direct"), ("obp-bilevel_v3", "bilevel", "bilevel_v3_s")):
        for i, sd in enumerate(SEEDS, 1):
            label = f"{label_prefix}{i}"
            wf = V2_BASE / f"{arm_dir}-{sd}" / "winner.json"
            entry = read(wf)["winner"]["entry"]
            entry_sha = _sha_obj(entry)

            # 1. Multi-prefix differing-suffix & differing-length OS-pipe causality check (120 vs 200 items)
            t_c0 = time.perf_counter()
            caus = verify_obp_multi_prefix_causality(
                mode, source=entry.get("source"), config=entry.get("config"), program=entry.get("program"),
            )
            caus_s = time.perf_counter() - t_c0

            # 2. 400-item OS-pipe execution vs batch/direct compute time
            t_p0 = time.perf_counter()
            pipe_dec = run_obp_isolated_pipe(
                mode, stream_parity, 1000,
                source=entry.get("source"), config=entry.get("config"), program=entry.get("program"),
            )
            pipe_e2e_s = time.perf_counter() - t_p0
            vp = verify_obp_strict(stream_parity, 1000, pipe_dec)

            # Compare against in-process batch evaluation for exact bin-count parity
            if mode == "bilevel":
                cfg = entry["config"]
                fn = obp.compile_obp_v2_program(entry["program"], action_space=cfg["action_space"])
                t_b0 = time.perf_counter()
                batch_dec, _ = run_obp_bucketed(stream_parity, 1000, fn, action_space=cfg["action_space"], b0=cfg["b0"], eps=cfg["eps"])
                pure_compute_s = time.perf_counter() - t_b0
                vb = verify_obp_strict(stream_parity, 1000, batch_dec)
                batch_bins = vb["bins_used"]
                decisions_exact = (pipe_dec == batch_dec)
            else:
                from bilevel_v2.obp_paired import evaluate_obp_linux
                b_row = evaluate_obp_linux("direct", [{"capacity": 1000, "items": stream_parity, "budget_s": 5.0}], source=entry["source"])[0]
                batch_bins = b_row.get("bins_used")
                pure_compute_s = float(b_row.get("elapsed_s", 0.0))
                decisions_exact = (vp["bins_used"] == batch_bins)

            rec = {
                "arm": label, "seed": sd, "mode": mode, "entry_sha256": entry_sha,
                "prefix_invariant": bool(caus["prefix_invariant"]),
                "causality_ok": bool(caus["ok"]),
                "pipe_bins_400": vp["bins_used"],
                "batch_bins_400": batch_bins,
                "pipe_batch_exact_match": bool(decisions_exact and vp["bins_used"] == batch_bins),
                "pipe_e2e_s": round(pipe_e2e_s, 4),
                "pure_compute_s": round(pure_compute_s, 4),
                "causality_check_s": round(caus_s, 4),
            }
            rows.append(rec)
            print(f"[OBP-PIPE-AUDIT] {label:14s} causality_ok={rec['causality_ok']} pipe_bins={rec['pipe_bins_400']} batch_bins={rec['batch_bins_400']} match={rec['pipe_batch_exact_match']} e2e={rec['pipe_e2e_s']}s pure={rec['pure_compute_s']}s", flush=True)

    write(audit_path, rows)
    with (DATA_DIR / "obp_pipe_audit.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return rows


if __name__ == "__main__":
    build_immutable_release_manifest()
    traj = decompose_trajectories()
    print("\n=== TRAJECTORY DECOMPOSITION ===")
    for r in traj:
        print(f"{r['arm']:16s} req={r['total_requests']:3d} (in={r['inner_requests']:3d}, out={r['outer_requests']:2d}/{r['outer_accepted']:2d}) | full={r['inner_full_feasible']:3d} part={r['inner_partial_only']:2d} dupS={r['inner_dup_source']:2d} dupB={r['inner_dup_behavior']:3d} novB={r['inner_novel_behavior']:3d} ref={r['inner_strict_refresh']:2d} fail={r['inner_failed']:3d} trunc={r['truncated']:3d}")
    run_obp_6_finalists_pipe_audit()
