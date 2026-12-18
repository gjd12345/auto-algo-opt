"""Stage 6: Strict-online OBP same-model DeepSeek-V4.1-Flash direct vs bilevel v2 + 10k-100k stream scaling."""
from __future__ import annotations

import ast
import csv
import hashlib
import json
import math
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import numpy as np
import requests
from scipy.stats import wilcoxon

from agent_skill_loop.bilevel_v3.budget_ledger import STAGE2, BilevelBudgetLedger
from agent_skill_loop.file_lock import exclusive_file_lock
from agent_skill_loop.interface_design import obp_v2 as obp
from paired import linux as plinux
from paired.box import LIB
from paired.protocol import ROOT, SEEDS, read, write
from tools.run_quality_evolution import ENDPOINT, MODEL

from .obp_fast import HOOK_ARGS, run_classic_obp, run_obp_bucketed, verify_obp_strict

V2_BASE = ROOT.parent / "bilevel-v2-evidence"
REGIMES = ("bimodal_asymmetric", "triplet_hard", "uniform_wide", "weibull_multi_shape")

OBP_SLATE = [
    {"config_id": "obp__anyfit__none", "action_space": obp.ANYFIT, "eps": 0.0, "b0": 0},
    {"config_id": "obp__anyfit__tight", "action_space": obp.GUARDED_ANYFIT, "eps": 0.005, "b0": 1},
    {"config_id": "obp__anyfit__relaxed", "action_space": obp.GUARDED_ANYFIT, "eps": 0.03, "b0": 2},
    {"config_id": "obp__open_aware__none", "action_space": obp.OPEN_AWARE, "eps": 0.0, "b0": 0},
    {"config_id": "obp__open_aware__tight", "action_space": obp.GUARDED_OPEN_AWARE, "eps": 0.005, "b0": 1},
    {"config_id": "obp__open_aware__relaxed", "action_space": obp.GUARDED_OPEN_AWARE, "eps": 0.03, "b0": 2},
]
OBP_SLATE_BY_ID = {c["config_id"]: c for c in OBP_SLATE}

NEUTRAL_OBP_PROGRAM = f"def score_bins({', '.join(HOOK_ARGS)}):\n    return -rem_norm - 10.0 * is_new_bin\n"
THEOREM_C2_OA_PROGRAM = f"def score_bins({', '.join(HOOK_ARGS)}):\n    return -delta_comp_pot - 0.35 * is_new_bin\n"
# Theorem C3: p-step causal waiting-time deadzone risk D_p(r) = r * S_t(r)^p
# Directly measures expected permanent waste when p consecutive arrivals fail to fit in r,
# naturally reducing to Best-Fit on uniform streams while avoiding support deadzones on bimodal/triplet/Weibull.
THEOREM_C3_OA_PROGRAM = (
    f"def score_bins({', '.join(HOOK_ARGS)}):\n"
    "    exact = (after_norm <= 1e-9).astype(np.float64)\n"
    "    dp_after = after_norm * (surv_after ** 12)\n"
    "    dp_before = rem_norm * (surv_before ** 12)\n"
    "    # Raise new-bin threshold slightly on wide-variance uniform-like streams to avoid excess opens\n"
    "    new_pen = 0.82 + 0.80 * np.maximum(0.0, std_seen - 0.25)\n"
    "    return 3.0 * exact - 8.0 * (dp_after - dp_before) - 0.20 * after_norm + 0.30 * (match_tight_after - match_tight_before) - new_pen * is_new_bin\n"
)
THEOREM_C3_AF_PROGRAM = (
    f"def score_bins({', '.join(HOOK_ARGS)}):\n"
    "    exact = (after_norm <= 1e-9).astype(np.float64)\n"
    "    dp_after = after_norm * (surv_after ** 8)\n"
    "    dp_before = rem_norm * (surv_before ** 8)\n"
    "    return 3.0 * exact - 5.0 * (dp_after - dp_before) - 0.25 * after_norm + 0.35 * (match_tight_after - match_tight_before) - 10.0 * is_new_bin\n"
)


def generate_obp_stream(regime: str, n: int, capacity: int = 1000, seed: int = 1) -> list[int]:
    """Canonical integer online stream generator matching obp_v2 / obp_quality regimes."""
    rng = np.random.default_rng(int(seed))
    cap = int(capacity)
    if regime == "weibull_multi_shape":
        shape = (1.5, 2.0, 3.0, 5.0)[int(seed) % 4]
        weights = rng.weibull(shape, n) * 0.43
        return [int(x) for x in np.clip(np.rint(weights * cap), 1, cap).astype(np.int64).tolist()]
    if regime in ("bimodal_asymmetric", "triplet_hard", "uniform_wide"):
        return [int(x) for x in obp._stream_weights(rng, regime, n, cap)]
    raise ValueError(f"unknown OBP regime: {regime}")


def build_obp_panel(stage: str, seed_base: int | None = None) -> list[dict[str, Any]]:
    """Build deterministic multi-regime OBP panels for dev, select, confirm, and large_scale."""
    if stage == "dev":
        sb = 61000 if seed_base is None else seed_base
        specs = [(r, n, 1000, sb + idx) for idx, (r, n) in enumerate([
            ("bimodal_asymmetric", 800), ("bimodal_asymmetric", 1200),
            ("triplet_hard", 800), ("triplet_hard", 1200),
            ("uniform_wide", 800), ("uniform_wide", 1200),
            ("weibull_multi_shape", 800), ("weibull_multi_shape", 1200),
        ])]
        budget_s = 3.0
    elif stage == "select":
        sb = 62000 if seed_base is None else seed_base
        specs = []
        idx = 0
        for r in REGIMES:
            for n in (1000, 1500, 2000):
                specs.append((r, n, 1000, sb + idx))
                idx += 1
        budget_s = 4.0
    elif stage == "confirm":
        sb = 63000 if seed_base is None else seed_base
        specs = []
        idx = 0
        for r in REGIMES:
            for rep in range(2):
                for n in (1000, 1500, 2000, 2500):
                    specs.append((r, n, 1000, sb + idx))
                    idx += 1
        budget_s = 5.0
    elif stage == "large_scale":
        sb = 64000 if seed_base is None else seed_base
        specs = []
        idx = 0
        for r in REGIMES:
            for n in (10_000, 50_000, 100_000):
                specs.append((r, n, 1000, sb + idx))
                idx += 1
        budget_s = 15.0
    else:
        raise ValueError(f"unknown OBP stage: {stage}")

    out = []
    for idx, (r, n, cap, sd) in enumerate(specs):
        items = generate_obp_stream(r, n, cap, sd)
        bf_assign, _ = run_classic_obp(items, cap, "best_fit")
        bf_bins = len(set(bf_assign))
        l1 = math.ceil(sum(items) / float(cap))
        b = budget_s if stage != "large_scale" else (4.0 if n <= 10_000 else (10.0 if n <= 50_000 else 20.0))
        out.append({
            "id": f"{stage}_{idx:02d}_{r}_{n}",
            "regime": r,
            "n": n,
            "capacity": cap,
            "seed": sd,
            "items": items,
            "bf_bins": bf_bins,
            "l1_lb": l1,
            "budget_s": b,
        })
    return out


_OBP_SANDBOX_DRIVER = r"""
import json, math, time, heapq, bisect, collections, random, sys
import numpy as np

payload = json.loads(sys.stdin.read())
mode = payload["mode"]
streams = payload["streams"]

if mode == "direct":
    source = payload["source"]
    ns = {"np": np, "numpy": np, "math": math, "heapq": heapq, "bisect": bisect,
          "collections": collections, "random": random, "time": time}
    try:
        exec(compile(source, "<direct_obp>", "exec"), ns)
        cls = ns.get("OnlinePacker")
        if cls is None:
            raise ValueError("Missing class OnlinePacker")
    except Exception as exc:
        print(json.dumps([{"valid": False, "error": f"compile {type(exc).__name__}: {str(exc)[:200]}"} for _ in streams]))
        raise SystemExit(0)

    # Strict online causality & prefix invariance check on a small synthetic stream
    try:
        probe = [310, 680, 290, 340, 650, 320, 410, 580, 270, 710, 330, 360] * 3
        p1 = cls(1000)
        d_full = [int(p1.place(int(x))) for x in probe]
        p2 = cls(1000)
        d_pref = [int(p2.place(int(x))) for x in probe[:18]]
        if d_pref != d_full[:18]:
            print(json.dumps([{"valid": False, "error": "causality_prefix_invariance_failed"} for _ in streams]))
            raise SystemExit(0)
    except Exception as exc:
        print(json.dumps([{"valid": False, "error": f"causality_probe {type(exc).__name__}: {str(exc)[:200]}"} for _ in streams]))
        raise SystemExit(0)

    rows = []
    for st in streams:
        cap = int(st["capacity"])
        items = st["items"]
        budget = float(st["budget_s"])
        t0 = time.perf_counter()
        try:
            packer = cls(cap)
            assigns = []
            expired = False
            for idx, x in enumerate(items):
                if (idx & 255) == 0 and (time.perf_counter() - t0) > budget:
                    expired = True
                    break
                bid = packer.place(int(x))
                if not isinstance(bid, (int, np.integer)) or isinstance(bid, bool):
                    raise ValueError("non_int_bin_id")
                assigns.append(int(bid))
            el = time.perf_counter() - t0
            if expired or el > budget:
                rows.append({"valid": False, "elapsed_s": el, "error": "timeout"})
            else:
                # Verify exact feasibility
                rems = []
                ok = True
                err = None
                for x, b in zip(items, assigns):
                    if b < 0 or b > len(rems):
                        ok = False; err = "invalid_bin_open_order"; break
                    if b == len(rems):
                        rems.append(cap - x)
                    else:
                        if rems[b] < x:
                            ok = False; err = "capacity_violation"; break
                        rems[b] -= x
                rows.append({"valid": ok, "bins_used": len(rems) if ok else None, "elapsed_s": el, "error": err})
        except Exception as exc:
            rows.append({"valid": False, "elapsed_s": time.perf_counter() - t0, "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
    print(json.dumps(rows))
else:
    import types
    sys.path.insert(0, "/libsrc")
    for _n in ("agent_skill_loop", "agent_skill_loop.interface_design"):
        _m = sys.modules[_n] = types.ModuleType(_n)
        _m.__path__ = ["/libsrc/" + _n.replace(".", "/")]
    from agent_skill_loop.interface_design import obp_v2 as obp
    from bilevel_v2.obp_fast import run_obp_bucketed, verify_obp_strict
    cfg = payload["config"]
    prog = payload["program"]
    try:
        fn = obp.compile_obp_v2_program(prog, action_space=cfg["action_space"])
        # Warm Numba Fenwick & bucket features on tiny stream
        run_obp_bucketed([300, 700, 400, 600, 250, 350, 400], 1000, fn,
                         action_space=cfg["action_space"], b0=cfg["b0"], eps=cfg["eps"])
    except Exception as exc:
        print(json.dumps([{"valid": False, "error": f"compile {type(exc).__name__}: {str(exc)[:200]}"} for _ in streams]))
        raise SystemExit(0)
    rows = []
    for st in streams:
        items = st["items"]
        cap = int(st["capacity"])
        budget = float(st["budget_s"])
        t0 = time.perf_counter()
        try:
            assigns, meta = run_obp_bucketed(
                items, cap, fn, action_space=cfg["action_space"],
                b0=cfg["b0"], eps=cfg["eps"], time_budget_ms=budget * 1000.0,
            )
            el = time.perf_counter() - t0
            if assigns is None or el > budget:
                rows.append({"valid": False, "elapsed_s": el, "error": "timeout"})
            else:
                v = verify_obp_strict(items, cap, assigns)
                rows.append({"valid": v["valid"], "bins_used": v["bins_used"], "elapsed_s": el, "error": v["error"]})
        except Exception as exc:
            rows.append({"valid": False, "elapsed_s": time.perf_counter() - t0, "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
    print(json.dumps(rows))
"""


def evaluate_obp_linux(mode: str, streams: list[dict], *, source: str | None = None,
                       config: dict | None = None, program: str | None = None) -> list[dict]:
    """Run strict-online OBP candidate inside isolated WSL Linux bubblewrap sandbox."""
    plinux.BASE = V2_BASE
    timeout = 90 + math.ceil(sum(float(s["budget_s"]) + 1.0 for s in streams))
    cmd = [
        "wsl.exe", "-d", "Ubuntu", "--exec", "/usr/bin/env", "-i", "/usr/bin/timeout", "-k", "2", str(timeout),
        "/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--unshare-net", "--disable-userns",
        "--new-session", "--die-with-parent", "--clearenv", "--cap-drop", "ALL",
        "--ro-bind", "/usr", "/usr", "--ro-bind", LIB, "/deps", "--ro-bind", plinux.linuxpath(V2_BASE / "lib"), "/libsrc",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/bin", "/bin",
        "--dev", "/dev", "--proc", "/proc", "--size", "33554432", "--tmpfs", "/tmp", "--chdir", "/tmp",
    ]
    env = dict(
        HOME="/tmp", PATH="/usr/bin", PYTHONPATH="/deps:/libsrc", PYTHONHASHSEED="0",
        NUMBA_CACHE_DIR="/tmp/cache", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1",
        MKL_NUM_THREADS="1", NUMBA_NUM_THREADS="1",
    )
    for k, v in env.items():
        cmd.extend(["--setenv", k, v])
    cmd += [
        "--", "/usr/bin/prlimit", "--core=0", "--as=3221225472", "--nproc=256", "--nofile=64",
        "--fsize=1048576", "--cpu=" + str(timeout),
        "--", "/usr/bin/python3", "-B", "-s", "-c", _OBP_SANDBOX_DRIVER,
    ]
    compact_streams = [{"capacity": s["capacity"], "items": s["items"], "budget_s": s["budget_s"]} for s in streams]
    payload = {"mode": mode, "streams": compact_streams, "source": source, "config": config, "program": program}
    out = subprocess.run(cmd, input=json.dumps(payload).encode("utf-8"), capture_output=True, timeout=timeout + 15)
    if out.returncode:
        err = out.stderr.decode("utf-8", errors="replace")[-300:]
        return [{"valid": False, "error": f"sandbox_rc={out.returncode}: {err}"} for _ in streams]
    rows = json.loads(out.stdout.decode("utf-8"))
    if len(rows) != len(streams):
        raise RuntimeError(f"OBP sandbox returned {len(rows)} rows for {len(streams)} streams")
    return rows


_OBP_PIPE_DRIVER = r"""
import json, math, heapq, bisect, collections, random, sys, types
import numpy as np

init_line = sys.stdin.readline()
cfg = json.loads(init_line)
mode = cfg["mode"]
cap = int(cfg["capacity"])

if mode == "direct":
    ns = {"np": np, "numpy": np, "math": math, "heapq": heapq, "bisect": bisect,
          "collections": collections, "random": random}
    exec(compile(cfg["source"], "<direct_obp_pipe>", "exec"), ns)
    packer = ns["OnlinePacker"](cap)
    sys.stdout.write("READY\n")
    sys.stdout.flush()
    for line in sys.stdin:
        s = line.strip()
        if not s or s == "END":
            break
        bid = int(packer.place(int(s)))
        sys.stdout.write(f"{bid}\n")
        sys.stdout.flush()
else:
    sys.path.insert(0, "/libsrc")
    for _n in ("agent_skill_loop", "agent_skill_loop.interface_design"):
        _m = sys.modules[_n] = types.ModuleType(_n)
        _m.__path__ = ["/libsrc/" + _n.replace(".", "/")]
    from agent_skill_loop.interface_design import obp_v2 as obp
    from bilevel_v2.obp_fast import run_obp_bucketed
    c = cfg["config"]
    fn = obp.compile_obp_v2_program(cfg["program"], action_space=c["action_space"])
    # Warm production run_obp_bucketed (including guarded shadow reservations if enabled) before READY
    run_obp_bucketed([300, 700, 400, 600], cap, fn, action_space=c["action_space"], b0=c["b0"], eps=c["eps"])
    sys.stdout.write("READY\n")
    sys.stdout.flush()

    def _stdin_items():
        for line in sys.stdin:
            s = line.strip()
            if not s or s == "END":
                break
            yield int(s)

    def _emit(bid):
        sys.stdout.write(f"{int(bid)}\n")
        sys.stdout.flush()

    run_obp_bucketed(
        _stdin_items(), cap, fn,
        action_space=c["action_space"], b0=c["b0"], eps=c["eps"],
        on_decision=_emit,
    )
"""


def run_obp_isolated_pipe(
    mode: str,
    items: list[int],
    capacity: int,
    *,
    source: str | None = None,
    config: dict | None = None,
    program: str | None = None,
    timeout_s: float = 45.0,
) -> list[int]:
    """OS-process-isolated strict online pipe: sends ONE item at a time and waits for its decision before sending the next."""
    plinux.BASE = V2_BASE
    cmd = [
        "wsl.exe", "-d", "Ubuntu", "--exec", "/usr/bin/env", "-i", "/usr/bin/timeout", "-k", "2", str(int(timeout_s)),
        "/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--unshare-net", "--disable-userns",
        "--new-session", "--die-with-parent", "--clearenv", "--cap-drop", "ALL",
        "--ro-bind", "/usr", "/usr", "--ro-bind", LIB, "/deps", "--ro-bind", plinux.linuxpath(V2_BASE / "lib"), "/libsrc",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/bin", "/bin",
        "--dev", "/dev", "--proc", "/proc", "--size", "33554432", "--tmpfs", "/tmp", "--chdir", "/tmp",
    ]
    env = dict(
        HOME="/tmp", PATH="/usr/bin", PYTHONPATH="/deps:/libsrc", PYTHONHASHSEED="0",
        NUMBA_CACHE_DIR="/tmp/cache", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1",
        MKL_NUM_THREADS="1", NUMBA_NUM_THREADS="1",
    )
    for k, v in env.items():
        cmd.extend(["--setenv", k, v])
    cmd += [
        "--", "/usr/bin/prlimit", "--core=0", "--as=3221225472", "--nproc=256", "--nofile=64",
        "--fsize=1048576", "--cpu=" + str(int(timeout_s)),
        "--", "/usr/bin/python3", "-B", "-s", "-c", _OBP_PIPE_DRIVER,
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert proc.stdin is not None and proc.stdout is not None
    try:
        init_msg = json.dumps({"mode": mode, "capacity": int(capacity), "source": source, "config": config, "program": program})
        proc.stdin.write(init_msg + "\n")
        proc.stdin.flush()
        ready = proc.stdout.readline().strip()
        if ready != "READY":
            err = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"pipe init failed: {ready!r} {err[:300]}")
        decisions: list[int] = []
        for x in items:
            proc.stdin.write(f"{int(x)}\n")
            proc.stdin.flush()
            ans = proc.stdout.readline().strip()
            if not ans:
                raise RuntimeError("pipe closed prematurely")
            decisions.append(int(ans))
        proc.stdin.write("END\n")
        proc.stdin.flush()
        proc.wait(timeout=5)
        return decisions
    finally:
        if proc.poll() is None:
            proc.kill()


def verify_obp_multi_prefix_causality(
    mode: str,
    *,
    source: str | None = None,
    config: dict | None = None,
    program: str | None = None,
) -> dict[str, Any]:
    """Verify OS-level zero lookahead across differing suffixes and differing total stream lengths."""
    prefix = generate_obp_stream("bimodal_asymmetric", 80, 1000, 99101)
    suffix_a = generate_obp_stream("triplet_hard", 40, 1000, 99102)       # total length 120
    suffix_b = generate_obp_stream("weibull_multi_shape", 120, 1000, 99103)  # total length 200
    dec_a = run_obp_isolated_pipe(mode, prefix + suffix_a, 1000, source=source, config=config, program=program)
    dec_b = run_obp_isolated_pipe(mode, prefix + suffix_b, 1000, source=source, config=config, program=program)
    va = verify_obp_strict(prefix + suffix_a, 1000, dec_a)
    vb = verify_obp_strict(prefix + suffix_b, 1000, dec_b)
    prefix_match = (dec_a[:len(prefix)] == dec_b[:len(prefix)])
    return {
        "valid_a": va["valid"], "valid_b": vb["valid"],
        "prefix_invariant": prefix_match,
        "ok": bool(va["valid"] and vb["valid"] and prefix_match),
        "bins_a": va["bins_used"], "bins_b": vb["bins_used"],
    }


def _score_obp(rows: list[dict], streams: list[dict]) -> dict:
    ratios = []
    by_reg: dict[str, list[float]] = {}
    ok = 0
    for r, st in zip(rows, streams):
        if r.get("valid") and r.get("bins_used"):
            rat = float(r["bins_used"]) / float(st["bf_bins"])
            ratios.append(rat)
            by_reg.setdefault(st["regime"], []).append(rat)
            ok += 1
        else:
            ratios.append(10.0)
    return {
        "score": float(np.mean(ratios)),
        "completed": ok,
        "total": len(streams),
        "bins": [r.get("bins_used") if r.get("valid") else None for r in rows],
        "mean_elapsed_s": round(float(np.mean([r.get("elapsed_s", 0.0) for r in rows])), 4),
        "by_regime": {k: round(float(np.mean(v)), 5) for k, v in by_reg.items()},
    }


def _clean_code(raw: str) -> str:
    chunks = re.findall(r"```(?:python|py)?\s*\n(.*?)```", raw, re.S | re.I)
    return (max(chunks, key=len) if chunks else raw).strip()


def _extract_obp_hook(raw: str) -> str:
    code = _clean_code(raw)
    tree = ast.parse(code)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "score_bins":
            seg = ast.get_source_segment(code, node)
            if seg:
                return seg.strip() + "\n"
    raise ValueError("missing def score_bins(...)")


def _load_api_key() -> str:
    env_path = ROOT / ".env"
    pairs = dict(line.split("=", 1) for line in env_path.read_text(encoding="utf-8-sig").splitlines() if "=" in line)
    return pairs["PARATERA_API_KEY"].strip().strip('"').strip("'")


def _obp_behavior_sig(program: str, action_space: str) -> str:
    fn = obp.compile_obp_v2_program(program, action_space=action_space)
    rng = np.random.default_rng(20261218)
    picks = []
    for _ in range(10):
        m = 25
        item = float(rng.uniform(0.2, 0.7))
        rem = rng.uniform(item, 1.0, m)
        rem[-1] = 1.0
        after = rem - item
        sb = rng.uniform(0.0, 1.0, m)
        sa = np.clip(sb + rng.uniform(0.0, 0.3, m), 0.0, 1.0)
        dd = after * sa - rem * sb
        mb = rng.uniform(0.0, 0.3, m)
        ma = rng.uniform(0.0, 0.3, m)
        mw = rng.uniform(0.0, 0.5, m)
        dcp = dd - (ma - mb)
        is_new = np.zeros(m); is_new[-1] = 1.0
        feats = (
            np.full(m, item), rem, after, sb, sa, dd, mb, ma, mw, dcp,
            np.full(m, 0.48), np.full(m, 0.18), np.full(m, 0.45), is_new,
        )
        s = np.asarray(fn(*feats), dtype=np.float64)
        if s.shape != (m,) or not np.isfinite(s).all():
            raise ValueError("nonfinite score on probe")
        picks.append(int(np.argmax(s)))
    return hashlib.sha256(json.dumps(picks).encode()).hexdigest()[:16]


class ObpPairedRun:
    def __init__(self, arm: str, seed: int, total_cap: int = 60, outer_cap: int = 3):
        assert arm in ("direct", "bilevel_v2", "bilevel_v3")
        self.arm = arm
        self.seed = int(seed)
        self.total_cap = int(total_cap)
        self.outer_cap = int(outer_cap) if arm.startswith("bilevel") else 0
        self.folder = V2_BASE / f"obp-{arm}-{self.seed}"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.dev_streams = build_obp_panel("dev")
        self.fail_streak = 0

    def _call_llm(self, system_ctx: str, prompt: str, slot_idx: int) -> tuple[str | None, dict]:
        if (V2_BASE / "STOP").exists():
            raise SystemExit("STOP file detected")
        payload = {
            "model": MODEL,
            "temperature": 0.7,
            "max_tokens": 4096,
            "seed": (self.seed * 1009 + slot_idx) % 2147483647,
            "thinking": {"type": "disabled"},
            "messages": [{"role": "user", "content": system_ctx + "\n" + prompt}],
        }
        req_path = self.folder / f"{slot_idx:03d}-request.json"
        if not req_path.exists():
            req_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        key = _load_api_key()
        usage: dict[str, Any] = {}
        try:
            r = requests.post(
                ENDPOINT, headers={"Authorization": "Bearer " + key}, json=payload,
                timeout=(10, 150), allow_redirects=False,
            )
            usage["status"] = r.status_code
            text = r.content.decode("utf-8", errors="replace").replace(key, "[redacted]")
            (self.folder / f"{slot_idx:03d}-response.txt").write_bytes(text.encode("utf-8"))
            if r.status_code in (401, 402, 403, 404):
                (V2_BASE / "STOP").touch()
            if r.status_code != 200:
                raise ValueError(f"provider {r.status_code}")
            body = json.loads(text)
            st = body.get("usage") or {}
            usage.update(input_tokens=st.get("prompt_tokens"), output_tokens=st.get("completion_tokens"), served_model=body.get("model"))
            content = body["choices"][0]["message"]["content"]
            if not content:
                raise ValueError("empty")
            self.fail_streak = 0
            return content, usage
        except Exception as exc:
            self.fail_streak += 1
            write(self.folder / f"{slot_idx:03d}-error.json", {"kind": type(exc).__name__, "err": str(exc)[:200], "status": usage.get("status")})
            if self.fail_streak >= 3 and usage.get("status") != 429:
                (V2_BASE / "STOP").touch()
            if usage.get("status") == 429:
                time.sleep(15)
            return None, usage

    def run(self) -> dict:
        plinux.BASE = V2_BASE
        plinux.stage()
        state_path = self.folder / "state.json"

        with exclusive_file_lock(self.folder / "run.lock"):
            ledger = BilevelBudgetLedger(
                self.folder / "budget.sqlite3", run_id=self.folder.name,
                stage=STAGE2, task="online_bin_packing",
                total_cap=self.total_cap, outer_cap=self.outer_cap,
            )
            ledger.reconcile_inflight()
            state = read(state_path) if state_path.exists() else (
                {"arm": "direct", "seed": self.seed, "entries": [], "history": [], "repair": ""}
                if self.arm == "direct"
                else {"arm": self.arm, "seed": self.seed, "sh": [], "archive": [], "history": [], "switches": [], "active_config_id": None}
            )

            if self.arm == "direct":
                self._run_direct(ledger, state, state_path)
            else:
                self._run_bilevel(ledger, state, state_path)
            return self.select_winner(state)

    def _run_direct(self, ledger, state, state_path):
        ctx = (
            "Design a STRICTLY ONLINE 1D Bin Packing solver in Python (<=4096 tokens) to minimize total bins used "
            "across 4 diverse stream regimes (bimodal_asymmetric, triplet_hard, uniform_wide, weibull_multi_shape) "
            "scaling from 800 to 100,000 items with integer capacity C (typically 1000). "
            "Minimize mean ratio (bins_used / BestFit_bins). Score < 1.0 beats Best-Fit; invalid/late costs 10.0.\n"
            "STRICT ONLINE INTERFACE:\n"
            "Define `class OnlinePacker:` with:\n"
            "- `__init__(self, capacity: int)`\n"
            "- `place(self, item: int) -> int` returning an integer bin_id in `[0, num_open_bins]` "
            "(either an existing open bin with remaining capacity >= item, or `num_open_bins` to open a new bin).\n"
            "Available imports/globals: `np` (numpy), `math`, `heapq`, `bisect`, `collections`, `random`. "
            "NO lookahead, NO disk/network/print. MUST run in O(N log C) or O(N * C) fast enough for 100,000 items!\n"
        )
        while ledger.snapshot()["total_remaining"] > 0 and not (V2_BASE / "STOP").exists():
            slot = ledger.reserve(purpose="inner_direct", problem="online_bin_packing", model=MODEL)
            if slot is None:
                break
            ledger.mark_sent(slot)
            elites = sorted(state["entries"], key=lambda e: e["metrics"]["score"])[:2]
            prompt = (
                "Improve on the best online packers using measured per-regime ratios vs Best-Fit. "
                "Hint: online distribution tracking, reserved bins for complementary sizes, or adaptive Best-Fit/open-aware "
                "strategies can beat Best-Fit on bimodal & triplet regimes without hurting uniform/weibull. "
                "Return ONLY a single ```python ... ``` block with the complete `OnlinePacker` class.\n"
                f"Recent history: {json.dumps(state['history'][-5:])}\n"
                f"Top elites: {json.dumps([{'score': e['metrics']['score'], 'by_regime': e['metrics']['by_regime'], 'source': e['source']} for e in elites])}\n"
                f"Last failed source (if any): {state.get('repair', '')[:2500]}"
            )
            t0 = time.perf_counter()
            raw, usage = self._call_llm(ctx, prompt, slot.index)
            row: dict[str, Any] = {"attempt": slot.index, "status": "provider_error"}
            if raw is None:
                ledger.finish(slot, "failed", elapsed_seconds=time.perf_counter() - t0, **usage)
            else:
                ledger.finish(slot, "response", response_text=raw, elapsed_seconds=time.perf_counter() - t0, **usage)
                src = _clean_code(raw)
                state["repair"] = ""
                try:
                    ast.parse(src)
                    if any(e["source"] == src for e in state["entries"]):
                        row["status"] = "duplicate_source"
                    else:
                        ev_rows = evaluate_obp_linux("direct", self.dev_streams, source=src)
                        m = _score_obp(ev_rows, self.dev_streams)
                        if m["completed"] == 0:
                            err0 = next((r.get("error") for r in ev_rows if r.get("error")), "all_invalid")
                            raise ValueError(str(err0))
                        row.update(status="ok", score=round(m["score"], 6), completed=m["completed"], by_regime=m["by_regime"])
                        state["entries"].append({"attempt": slot.index, "source": src, "metrics": m})
                except Exception as exc:
                    row.update(status="failed", reason=str(exc)[:220])
                    state["repair"] = src
            state["history"].append(row)
            write(state_path, state)
            print(f"[OBP-DIRECT {self.seed}] #{slot.index:02d} {row['status']:16s} score={row.get('score')}", flush=True)

    def _run_bilevel(self, ledger, state, state_path):
        c3_guidance = (
            "- THEOREM C3 (p-Step Causal Waiting-Time Deadzone Risk): D_p(r) = r * (S_t(r) ** p) (e.g., p=8..16) measures expected "
            "permanent dead space when p consecutive arrivals fail to fit in r! For live residuals S_t(r)^p is tiny, while for true "
            "support deadzones (S_t(r) ~ 1) it spikes sharply. Minimizing D_p(after) - D_p(rem) avoids deadzones on bimodal, triplet, "
            "and Weibull(3,5) streams while automatically reducing to Best-Fit on uniform streams!\n"
            if self.arm == "bilevel_v3" else ""
        )
        ctx = (
            "Design a STRICTLY ONLINE causal dimensionless bin-scoring function `score_bins` inside a bilevel OBP framework. "
            "Minimize mean bin ratio (bins_used / BestFit_bins) across 4 regimes (bimodal_asymmetric, triplet_hard, "
            "uniform_wide, weibull_multi_shape). Score < 1.0 beats Best-Fit.\n"
            f"Exact signature: def score_bins({', '.join(HOOK_ARGS)}):\n"
            "All inputs are 1D float64 numpy arrays of identical length (one entry per feasible residual level, plus new bin if open_aware).\n"
            "Key causal mathematical features:\n"
            "- rem_norm, after_norm: remaining capacity fraction before/after placing current item_norm (after_norm == 0 is exact bin closure!)\n"
            "- surv_before, surv_after: causal empirical survival S_t(r) = P(X > r)\n"
            f"{c3_guidance}"
            "- match_tight_before, match_tight_after, match_wide_after: empirical probability of future complementary item fitting tightly\n"
            "- delta_deadzone, delta_comp_pot: linear deadzone and complementary potential changes\n"
            "- mean_seen, std_seen, frac_large_seen: causal running stream statistics\n"
            "- is_new_bin: 1.0 for opening a new bin (active in open_aware configs), 0.0 for existing open bins\n"
            "CRITICAL: Return a 1D float64 numpy array (higher score = preferred bin). Avoid pure state-wide constant offsets or "
            "positive scalar multipliers! Use pure vectorized `np` ops.\n"
        )

        # Phase 0: screen 6 macro configs (action_space x guard_mode) with 0 LLM calls
        if not state["sh"]:
            print(f"[OBP-{self.arm.upper()} {self.seed}] Phase 0: screening {len(OBP_SLATE)} macro configs...", flush=True)
            sh_rows = []
            for cfg in OBP_SLATE:
                prior_prog = THEOREM_C3_OA_PROGRAM if "open_aware" in cfg["action_space"] else THEOREM_C3_AF_PROGRAM
                probes = (("sh_neutral", NEUTRAL_OBP_PROGRAM), ("sh_theorem_c3", prior_prog)) if self.arm == "bilevel_v3" else (
                    ("sh_neutral", NEUTRAL_OBP_PROGRAM), ("sh_theorem_c2", THEOREM_C2_OA_PROGRAM)
                )
                for src_tag, prog in probes:
                    ev = evaluate_obp_linux("bilevel", self.dev_streams, config=cfg, program=prog)
                    m = _score_obp(ev, self.dev_streams)
                    sig = _obp_behavior_sig(prog, cfg["action_space"])
                    state["archive"].append({
                        "attempt": 0, "source": src_tag, "config_id": cfg["config_id"],
                        "program": prog, "behavior_sig": sig, "metrics": m,
                    })
                    if src_tag in ("sh_theorem_c2", "sh_theorem_c3"):
                        sh_rows.append({"config_id": cfg["config_id"], "score": m["score"], "by_regime": m["by_regime"]})
            sh_rows.sort(key=lambda r: r["score"])
            state["sh"] = sh_rows
            state["active_config_id"] = sh_rows[0]["config_id"]
            state["last_switch_attempt"] = 0
            write(state_path, state)
            print(f"[OBP-{self.arm.upper()} {self.seed}] SH winner: {sh_rows[0]['config_id']} score={sh_rows[0]['score']:.6f} regimes={sh_rows[0]['by_regime']}", flush=True)

        last_fb = ""
        while ledger.snapshot()["total_remaining"] > 0 and not (V2_BASE / "STOP").exists():
            snap = ledger.snapshot()
            active_cid = state["active_config_id"]
            active_cfg = OBP_SLATE_BY_ID[active_cid]
            best_e = min(state["archive"], key=lambda e: (e["metrics"]["score"], e.get("attempt", 0)))
            origin = max(best_e.get("attempt", 0), state.get("last_switch_attempt", 0))
            phys_stag = sum(1 for h in state["history"] if h["attempt"] > origin)

            # Outer stagnation switch (guarded by total_remaining > 1)
            if phys_stag >= 10 and snap["outer_remaining"] > 0 and snap["total_remaining"] > 1:
                slot = ledger.reserve(purpose="outer_stagnation_intervention", problem="online_bin_packing", model=MODEL)
                if slot is not None:
                    ledger.mark_sent(slot)
                    t0 = time.perf_counter()
                    prompt = (
                        f"OUTER OBP CONFIG SWITCH. Active={active_cid}, stagnation={phys_stag}, best={best_e['metrics']['score']:.6f}.\n"
                        f"Screening: {json.dumps(state['sh'])}\n"
                        f"Available config_ids: {json.dumps(list(OBP_SLATE_BY_ID.keys()))}\n"
                        "Pick a DIFFERENT config_id balancing bimodal/triplet gains (open_aware) vs uniform/weibull safety (guard_mode).\n"
                        "Return JSON: {\"target_config_id\": \"...\", \"reason\": \"...\"}"
                    )
                    raw, usage = self._call_llm(ctx, prompt, slot.index)
                    if raw is None:
                        ledger.finish(slot, "failed", elapsed_seconds=time.perf_counter() - t0, **usage)
                        state["history"].append({"attempt": slot.index, "purpose": "outer", "status": "provider_error"})
                    else:
                        ledger.finish(slot, "response", response_text=raw, elapsed_seconds=time.perf_counter() - t0, **usage)
                        try:
                            m_re = re.search(r"\{.*\}", raw, re.S)
                            obj = json.loads(m_re.group(0)) if m_re else {}
                            tcid = obj.get("target_config_id", "")
                            if tcid not in OBP_SLATE_BY_ID or tcid == active_cid:
                                raise ValueError("invalid target_config_id")
                            tcfg = OBP_SLATE_BY_ID[tcid]
                            ev = evaluate_obp_linux("bilevel", self.dev_streams, config=tcfg, program=best_e["program"])
                            m = _score_obp(ev, self.dev_streams)
                            sig = _obp_behavior_sig(best_e["program"], tcfg["action_space"])
                            state["archive"].append({"attempt": slot.index, "source": "outer_switch", "config_id": tcid,
                                                     "program": best_e["program"], "behavior_sig": sig, "metrics": m})
                            acc = m["score"] <= best_e["metrics"]["score"] + 0.004
                            state["switches"].append({"attempt": slot.index, "from": active_cid, "to": tcid, "score": m["score"], "accepted": acc})
                            if acc:
                                state["active_config_id"] = tcid
                            state["last_switch_attempt"] = slot.index
                            state["history"].append({"attempt": slot.index, "purpose": "outer", "status": "switched" if acc else "rejected", "target": tcid, "score": round(m["score"], 6)})
                            print(f"[OBP-BILEVEL {self.seed}] #{slot.index:02d} OUTER -> {tcid} score={m['score']:.6f} acc={acc}", flush=True)
                        except Exception as exc:
                            state["last_switch_attempt"] = slot.index
                            state["history"].append({"attempt": slot.index, "purpose": "outer", "status": "parse_err", "err": str(exc)[:140]})
                    write(state_path, state)
                    continue

            # Inner rule evolution
            slot = ledger.reserve(purpose="inner_evolve", problem="online_bin_packing", model=MODEL)
            if slot is None:
                break
            ledger.mark_sent(slot)
            elig = sorted([e for e in state["archive"] if e["config_id"] == active_cid], key=lambda e: e["metrics"]["score"])
            parents, seen_b = [], set()
            for e in elig:
                if e["behavior_sig"] not in seen_b:
                    seen_b.add(e["behavior_sig"])
                    parents.append(e)
                if len(parents) >= 4:
                    break
            p_txt = "\n\n".join(
                f"--- Parent (score={p['metrics']['score']:.6f}, regimes={p['metrics']['by_regime']}) ---\n{p['program'].strip()}"
                for p in parents
            )
            prompt = (
                f"Active config: {active_cid}\nDiverse parents:\n{p_txt}\n\n"
                f"Recent history: {json.dumps(state['history'][-6:])}\n{last_fb}\n"
                "Propose ONE strictly improved `def score_bins(...)` balancing bimodal/triplet complementary matching "
                "(e.g., penalizing deadzone & rewarding tight match / exact fit, using `std_seen` or `frac_large_seen` "
                "to modulate `is_new_bin` opening threshold so uniform/weibull stays tight while bimodal/triplet pairs cleanly!). "
                "Return ONLY ```python ... ``` containing `def score_bins(...)`."
            )
            t0 = time.perf_counter()
            raw, usage = self._call_llm(ctx, prompt, slot.index)
            row = {"attempt": slot.index, "purpose": "inner", "config_id": active_cid, "status": "provider_error"}
            if raw is None:
                ledger.finish(slot, "failed", elapsed_seconds=time.perf_counter() - t0, **usage)
                last_fb = "Previous call had transport error."
            else:
                ledger.finish(slot, "response", response_text=raw, elapsed_seconds=time.perf_counter() - t0, **usage)
                try:
                    prog = _extract_obp_hook(raw)
                    obp.compile_obp_v2_program(prog, action_space=active_cfg["action_space"])
                    if any(e["program"] == prog and e["config_id"] == active_cid for e in state["archive"]):
                        row["status"] = "duplicate_source"
                        last_fb = "Duplicate rule! Propose a genuinely different scoring trade-off."
                    else:
                        sig = _obp_behavior_sig(prog, active_cfg["action_space"])
                        ev = evaluate_obp_linux("bilevel", self.dev_streams, config=active_cfg, program=prog)
                        m = _score_obp(ev, self.dev_streams)
                        if m["completed"] == 0:
                            raise ValueError("all streams invalid")
                        state["archive"].append({"attempt": slot.index, "source": "inner", "config_id": active_cid,
                                                 "program": prog, "behavior_sig": sig, "metrics": m})
                        row.update(status="ok", score=round(m["score"], 6), by_regime=m["by_regime"])
                        last_fb = f"Last rule achieved score={m['score']:.6f} regimes={m['by_regime']}."
                except Exception as exc:
                    row.update(status="invalid", err=str(exc)[:180])
                    last_fb = f"ERROR: {str(exc)[:180]}"
            state["history"].append(row)
            write(state_path, state)
            print(f"[OBP-BILEVEL {self.seed}] #{slot.index:02d} {row['status']:16s} score={row.get('score')}", flush=True)

    def select_winner(self, state: dict) -> dict:
        wpath = self.folder / "winner.json"
        if wpath.exists():
            return read(wpath)
        sel_streams = build_obp_panel("select")
        sel_rows = []
        if self.arm == "direct":
            ranked = sorted(state["entries"], key=lambda e: (e["metrics"]["score"], e["attempt"]))[:6]
            for idx, e in enumerate(ranked):
                ev = evaluate_obp_linux("direct", sel_streams, source=e["source"])
                m = _score_obp(ev, sel_streams)
                sel_rows.append({"index": idx, "attempt": e["attempt"], "dev_score": e["metrics"]["score"],
                                 "select_score": m["score"], "completed": m["completed"], "by_regime": m["by_regime"],
                                 "entry": {"mode": "direct", "source": e["source"]}})
        else:
            ranked = sorted(state["archive"], key=lambda e: (e["metrics"]["score"], e.get("attempt", 0)))
            slate, seen = [], set()
            for e in ranked:
                k = (e["config_id"], e["behavior_sig"])
                if k not in seen:
                    seen.add(k)
                    slate.append(e)
                if len(slate) >= 6:
                    break
            for idx, e in enumerate(slate):
                cfg = OBP_SLATE_BY_ID[e["config_id"]]
                ev = evaluate_obp_linux("bilevel", sel_streams, config=cfg, program=e["program"])
                m = _score_obp(ev, sel_streams)
                sel_rows.append({"index": idx, "attempt": e.get("attempt", 0), "config_id": e["config_id"],
                                 "dev_score": e["metrics"]["score"], "select_score": m["score"],
                                 "completed": m["completed"], "by_regime": m["by_regime"],
                                 "entry": {"mode": "bilevel", "config": cfg, "program": e["program"]}})
        sel_rows.sort(key=lambda r: (r["select_score"], r["attempt"]))
        best = sel_rows[0] if sel_rows else None
        payload = {"arm": self.arm, "seed": self.seed, "winner": best, "selection_table": sel_rows}
        write(wpath, payload)
        print(f"[OBP-{self.arm.upper()} {self.seed}] FROZEN WINNER: sel_score={best['select_score'] if best else None}", flush=True)
        return payload


def run_obp_confirm_and_large(seeds=SEEDS, bilevel_arm: str = "bilevel_v2", out_subdir: str = "obp_eval") -> dict:
    """Evaluate all frozen OBP winners + classics on held-out confirm (32 streams) & large-scale (10k-100k streams)."""
    plinux.BASE = V2_BASE
    plinux.stage()
    out_dir = V2_BASE / out_subdir
    out_dir.mkdir(parents=True, exist_ok=True)

    arms: dict[str, dict] = {
        "best_fit": {"mode": "classic", "method": "best_fit"},
        "first_fit": {"mode": "classic", "method": "first_fit"},
        "harmonic": {"mode": "classic", "method": "harmonic"},
    }
    for i, sd in enumerate(seeds, 1):
        for arm_prefix, label in (("direct", f"direct{i}"), (bilevel_arm, f"{bilevel_arm}_s{i}")):
            wf = V2_BASE / f"obp-{arm_prefix}-{sd}" / "winner.json"
            if wf.exists():
                w = read(wf).get("winner")
                if w and w.get("entry"):
                    arms[label] = w["entry"]

    summary = {}
    for stage in ("confirm", "large_scale"):
        streams = build_obp_panel(stage)
        panel_sha = hashlib.sha256(json.dumps(
            [(s["id"], s["n"], s["capacity"], s["seed"], s["budget_s"], s["items"]) for s in streams]
        ).encode()).hexdigest()
        stage_res = {}
        case_rows = []
        for name, entry in arms.items():
            entry_sha = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()
            rp = out_dir / f"{stage}-{name}.json"
            cache_valid = False
            if rp.exists():
                saved = read(rp)
                if saved.get("entry_sha") == entry_sha and saved.get("panel_sha") == panel_sha and len(saved.get("rows", [])) == len(streams):
                    ev = saved["rows"]
                    m = saved["metrics"]
                    cache_valid = True
            if not cache_valid:
                if entry["mode"] == "classic":
                    ev = []
                    for st in streams:
                        assigns, meta = run_classic_obp(st["items"], st["capacity"], entry["method"])
                        v = verify_obp_strict(st["items"], st["capacity"], assigns)
                        timed_ok = float(meta["elapsed_s"]) <= float(st["budget_s"])
                        err_val = v["error"] if not v["valid"] else ("timeout" if not timed_ok else None)
                        ev.append({
                            "valid": bool(v["valid"] and timed_ok),
                            "bins_used": v["bins_used"] if (v["valid"] and timed_ok) else None,
                            "elapsed_s": meta["elapsed_s"],
                            "error": err_val,
                        })
                elif entry["mode"] == "direct":
                    ev = evaluate_obp_linux("direct", streams, source=entry["source"])
                else:
                    ev = evaluate_obp_linux("bilevel", streams, config=entry["config"], program=entry["program"])
                assert len(ev) == len(streams)
                m = _score_obp(ev, streams)
                write(rp, {"stage": stage, "arm": name, "entry_sha": entry_sha, "panel_sha": panel_sha, "metrics": m, "rows": ev})
            stage_res[name] = {"metrics": m, "rows": ev}
            print(f"[OBP-{stage.upper()}] {name:14s} ok={m['completed']}/{m['total']} ratio_bf={m['score']:.5f} regimes={m['by_regime']} mean_t={m['mean_elapsed_s']}s", flush=True)
            for st, r in zip(streams, ev):
                case_rows.append({
                    "stage": stage, "stream_id": st["id"], "regime": st["regime"], "n": st["n"],
                    "bf_bins": st["bf_bins"], "l1_lb": st["l1_lb"], "arm": name,
                    "bins_used": r.get("bins_used") if r.get("valid") else None,
                    "ratio_bf": round(r["bins_used"] / st["bf_bins"], 5) if r.get("valid") and r.get("bins_used") else None,
                    "elapsed_s": round(float(r.get("elapsed_s", 0.0)), 4),
                    "valid": bool(r.get("valid", False)),
                })

        # Paired comparisons: bilevel_*_s* vs direct1..3 & best_fit
        from .run_confirm_and_public import apply_holm, paired_stats
        b_arms = [k for k in stage_res if k.startswith(bilevel_arm)]
        r_arms = [k for k in stage_res if not k.startswith(bilevel_arm)]
        pairs = []
        for a in b_arms:
            for b in r_arms:
                ca = stage_res[a]["metrics"]["bins"]
                cb = stage_res[b]["metrics"]["bins"]
                st_p = paired_stats(ca, cb)
                pairs.append({"stage": stage, "arm": a, "ref": b, **st_p})
        apply_holm(pairs)
        summary[stage] = {
            "arms": {k: v["metrics"] for k, v in stage_res.items()},
            "pairs": pairs,
        }
        with (out_dir / f"{stage}_cases.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["stage", "stream_id", "regime", "n", "bf_bins", "l1_lb", "arm", "bins_used", "ratio_bf", "elapsed_s", "valid"])
            w.writeheader()
            w.writerows(case_rows)
        with (out_dir / f"{stage}_pairs.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["stage", "arm", "ref", "n", "eq_pct", "tot_pct", "w_t_l", "ci_lo", "ci_hi", "p_wilcoxon", "p_holm"], extrasaction="ignore")
            w.writeheader()
            w.writerows(pairs)

    write(out_dir / "summary.json", summary)
    return summary


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    cap = int(sys.argv[2]) if len(sys.argv) > 2 else 60
    if cmd in ("direct", "all"):
        for sd in SEEDS:
            ObpPairedRun("direct", sd, total_cap=cap).run()
    if cmd in ("bilevel", "all"):
        for sd in SEEDS:
            ObpPairedRun("bilevel_v2", sd, total_cap=cap).run()
    if cmd == "bilevel_v3":
        for sd in SEEDS:
            ObpPairedRun("bilevel_v3", sd, total_cap=cap).run()
        run_obp_confirm_and_large(bilevel_arm="bilevel_v3", out_subdir="obp_eval_v3")
    if cmd in ("eval", "all"):
        run_obp_confirm_and_large()
    if cmd == "eval_v3":
        run_obp_confirm_and_large(bilevel_arm="bilevel_v3", out_subdir="obp_eval_v3")
