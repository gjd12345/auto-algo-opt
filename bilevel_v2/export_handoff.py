"""Aggregate all bilevel_v2 CVRP/TSP/OBP confirmation, large-scale, and efficiency evidence."""
from __future__ import annotations

import csv
import hashlib
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
V2_BASE = ROOT.parent / "bilevel-v2-evidence"
OLD_BASE = ROOT.parent / "paired-evidence-960"
HANDOFF_DIR = ROOT / "docs/bilevel-v2-handoff"
DATA_DIR = HANDOFF_DIR / "data"


def _read(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def collect_efficiency() -> list[dict]:
    rows = []
    # New bilevel_v2 & OBP paired runs
    for label, folder_prefix, base in [
        ("TSP 双层自动设计（升级版）", "tsp-bilevel-v2", V2_BASE),
        ("CVRP 双层自动设计（编译升级版）", "cvrp-bilevel-v2", V2_BASE),
        ("OBP 直接生成完整求解器", "obp-direct", V2_BASE),
        ("OBP 双层自动设计（Theorem C3 升级版）", "obp-bilevel_v3", V2_BASE),
    ]:
        tot_req = ok = dup = fail = switches = sw_acc = 0
        in_tok = out_tok = trunc = 0
        for sd in (202612141, 202612142, 202612143):
            fld = base / f"{folder_prefix}-{sd}"
            st = _read(fld / "state.json")
            for h in st["history"]:
                tot_req += 1
                s = str(h.get("status", ""))
                if s.startswith("ok") or s in ("switched", "switch_rejected", "rejected"):
                    ok += 1
                elif s == "duplicate_source":
                    dup += 1
                else:
                    fail += 1
            for sw in st.get("switches", []):
                switches += 1
                if sw.get("accepted"):
                    sw_acc += 1
            for rp in fld.glob("*-response.txt"):
                try:
                    body = json.loads(rp.read_text(encoding="utf-8"))
                    u = body.get("usage") or {}
                    in_tok += int(u.get("prompt_tokens") or 0)
                    out_tok += int(u.get("completion_tokens") or 0)
                    ch = (body.get("choices") or [{}])[0]
                    if ch.get("finish_reason") == "length":
                        trunc += 1
                except Exception:
                    pass
        rows.append({
            "group": label, "prefix": folder_prefix,
            "requests": tot_req, "valid_eval": ok, "duplicate": dup, "failed": fail,
            "truncated": trunc, "outer_switches": switches, "outer_accepted": sw_acc,
            "input_tokens": in_tok, "output_tokens": out_tok,
        })

    # Historical TSP/CVRP direct from paired-evidence-960 for side-by-side comparison
    for label, task, arm in [
        ("TSP 直接生成完整求解器（基线组）", "tsp", "direct"),
        ("CVRP 直接生成完整求解器（基线组）", "cvrp", "direct"),
    ]:
        tot_req = ok = dup = fail = trunc = 0
        in_tok = out_tok = 0
        for sd in (202612141, 202612142, 202612143):
            fld = OLD_BASE / f"{task}-{arm}-{sd}"
            st = _read(fld / "direct.json")
            for h in st["history"]:
                tot_req += 1
                s = str(h.get("status", ""))
                if s == "ok":
                    ok += 1
                elif s == "duplicate_source":
                    dup += 1
                else:
                    fail += 1
            for rp in fld.glob("*-response.txt"):
                try:
                    body = json.loads(rp.read_text(encoding="utf-8"))
                    u = body.get("usage") or {}
                    in_tok += int(u.get("prompt_tokens") or 0)
                    out_tok += int(u.get("completion_tokens") or 0)
                    ch = (body.get("choices") or [{}])[0]
                    if ch.get("finish_reason") == "length":
                        trunc += 1
                except Exception:
                    pass
        rows.append({
            "group": label, "prefix": f"{task}-{arm}",
            "requests": tot_req, "valid_eval": ok, "duplicate": dup, "failed": fail,
            "truncated": trunc, "outer_switches": 0, "outer_accepted": 0,
            "input_tokens": in_tok, "output_tokens": out_tok,
        })
    return rows


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    # Copy compact CSVs and summary JSONs to docs/bilevel-v2-handoff/data/
    copies = [
        (V2_BASE / "confirm_synthetic/pairs.csv", DATA_DIR / "routing_confirm_pairs.csv"),
        (V2_BASE / "confirm_synthetic/summary.json", DATA_DIR / "routing_confirm_summary.json"),
        (V2_BASE / "confirm_synthetic/cvrp_3seeds_pairs.csv", DATA_DIR / "cvrp_3seeds_confirm_pairs.csv"),
        (V2_BASE / "public_large/cases.csv", DATA_DIR / "routing_public_large_cases.csv"),
        (V2_BASE / "public_large/pairs.csv", DATA_DIR / "routing_public_large_pairs.csv"),
        (V2_BASE / "public_large/summary.json", DATA_DIR / "routing_public_large_summary.json"),
        (V2_BASE / "public_large/cvrp_3seeds_pairs.csv", DATA_DIR / "cvrp_3seeds_public_pairs.csv"),
        (V2_BASE / "public_tsplib12/cases.csv", DATA_DIR / "tsplib12_public_cases.csv"),
        (V2_BASE / "public_tsplib12/pairs.csv", DATA_DIR / "tsplib12_public_pairs.csv"),
        (V2_BASE / "public_tsplib12/summary.json", DATA_DIR / "tsplib12_public_summary.json"),
        (V2_BASE / "obp_eval_v3/confirm_cases.csv", DATA_DIR / "obp_v3_confirm_cases.csv"),
        (V2_BASE / "obp_eval_v3/confirm_pairs.csv", DATA_DIR / "obp_v3_confirm_pairs.csv"),
        (V2_BASE / "obp_eval_v3/large_scale_cases.csv", DATA_DIR / "obp_v3_large_scale_cases.csv"),
        (V2_BASE / "obp_eval_v3/large_scale_pairs.csv", DATA_DIR / "obp_v3_large_scale_pairs.csv"),
        (V2_BASE / "obp_eval_v3/summary.json", DATA_DIR / "obp_v3_summary.json"),
        (V2_BASE / "diagnostics/tsp_diag_summary.json", DATA_DIR / "tsp_diag_summary.json"),
        (V2_BASE / "diagnostics/cvrp_diag_summary.json", DATA_DIR / "cvrp_diag_summary.json"),
    ]
    for src, dst in copies:
        shutil.copy2(src, dst)

    eff = collect_efficiency()
    (DATA_DIR / "generation_efficiency.json").write_text(json.dumps(eff, indent=2, ensure_ascii=False), encoding="utf-8")
    with (DATA_DIR / "generation_efficiency.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(eff[0].keys()))
        w.writeheader()
        w.writerows(eff)

    # Generate SHA256SUMS for key local artifacts
    manifest_lines = []
    for p in sorted(V2_BASE.rglob("*.json")) + sorted(V2_BASE.rglob("*.csv")):
        if "lib" in p.parts:
            continue
        h = hashlib.sha256(p.read_bytes()).hexdigest()
        manifest_lines.append(f"{h}  {p.relative_to(V2_BASE).as_posix()}")
    (V2_BASE / "SHA256SUMS.txt").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")

    # Print full verified summary
    print("=== OBP PAIRED STATS ===")
    obp_sum = _read(V2_BASE / "obp_eval/summary.json")
    for st in ("confirm", "large_scale"):
        print(f"--- OBP {st} ---")
        for k, v in obp_sum[st]["arms"].items():
            print(f"  {k:14s}: ok={v['completed']}/{v['total']} ratio_bf={v['score']:.5f} regimes={v['by_regime']} t={v['mean_elapsed_s']}s")
        for r in obp_sum[st]["pairs"]:
            if r["ref"] in ("best_fit", "direct1", "direct2", "direct3"):
                print(f"  {r['arm']:13s} vs {r['ref']:8s} | eq={r['eq_pct']:+7.4f}% tot={r['tot_pct']:+7.4f}% W/T/L={r['w_t_l']:7s} CI=[{r['ci_lo']},{r['ci_hi']}] p_holm={r.get('p_holm')}")

    print("\n=== PUBLIC LARGE-SCALE PER-INSTANCE (CVRP & TSP) ===")
    with (V2_BASE / "public_large/cases.csv").open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    by_inst: dict[tuple[str, str, str, str, str], dict[str, str]] = {}
    for r in rows:
        k = (r["task"], r["instance"], r["n"], r["budget_s"], r["ref"])
        by_inst.setdefault(k, {})[r["arm"]] = f"{r['cost']} ({r['gap_pct']}%)"
    for k, m in by_inst.items():
        task, inst, n, b, ref = k
        if task == "cvrp":
            print(f"CVRP {inst:14s} n={n:4s} {b:4s}s ref={ref:9s} | cl={m.get('classic')} | d3={m.get('direct3')} | v2={m.get('bilevel_v2')}")
        else:
            print(f"TSP  {inst:14s} n={n:4s} {b:4s}s ref={ref:9s} | cl={m.get('classic')} | d3={m.get('direct3')} | s1={m.get('bilevel_v2_s1')} | s2={m.get('bilevel_v2_s2')} | s3={m.get('bilevel_v2_s3')}")

    print("\n=== GENERATION EFFICIENCY ===")
    for r in eff:
        print(f"{r['prefix']:16s} req={r['requests']:3d} ok={r['valid_eval']:3d} dup={r['duplicate']:3d} fail={r['failed']:3d} trunc={r['truncated']:3d} sw={r['outer_accepted']}/{r['outer_switches']} in={r['input_tokens']} out={r['output_tokens']}")


if __name__ == "__main__":
    main()
