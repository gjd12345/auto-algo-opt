"""Same-model (DeepSeek-V4.1-Flash) 3x60 bilevel v2 search for TSP with extended macro-paradigm space."""
from __future__ import annotations

import ast
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

import numpy as np
import requests

from agent_skill_loop.bilevel_v3.budget_ledger import STAGE2, BilevelBudgetLedger
from agent_skill_loop.file_lock import exclusive_file_lock
from agent_skill_loop.interface_design.tsp_v2 import (
    ALPHA_FEATURES,
    CLASSIC_TSP_V2_PROGRAM,
    THEOREM_B2_ANALYTICAL_PROGRAM,
)
from decision.behavior import detect_common_factor_degeneracy
from decision.data import balanced_cases, valid
from paired import linux as plinux
from paired.protocol import BASE as OLD_BASE, ROOT, SEEDS, panel, read, score, values, write
from tools.run_quality_evolution import ENDPOINT, MODEL

from .tsp_solver import compile_tsp_v2_hook
from .tsp_space import TspV2Config

V2_BASE = ROOT.parent / "bilevel-v2-evidence"

# 8-config orthogonal macro-paradigm screening slate covering GLS + ILS, single/multi-start,
# alpha_1tree/geometric_knn, two_or_opt/adaptive_depth, and standard/guided kicks.
TSP_V2_SLATE: list[TspV2Config] = [
    TspV2Config({"init": "single_start", "candidate_graph": "alpha_1tree",
                 "local_search": "two_three_or_opt", "paradigm": "gls", "perturbation": "standard_kick"}),
    TspV2Config({"init": "multi_start_diverse", "candidate_graph": "alpha_1tree",
                 "local_search": "two_or_opt", "paradigm": "gls", "perturbation": "standard_kick"}),
    TspV2Config({"init": "single_start", "candidate_graph": "geometric_knn",
                 "local_search": "two_or_opt", "paradigm": "ils", "perturbation": "standard_kick"}),
    TspV2Config({"init": "multi_start_diverse", "candidate_graph": "geometric_knn",
                 "local_search": "two_or_opt", "paradigm": "ils", "perturbation": "standard_kick"}),
    TspV2Config({"init": "multi_start_diverse", "candidate_graph": "alpha_1tree",
                 "local_search": "two_or_opt", "paradigm": "ils", "perturbation": "standard_kick"}),
    TspV2Config({"init": "multi_start_diverse", "candidate_graph": "alpha_1tree",
                 "local_search": "two_or_opt", "paradigm": "ils", "perturbation": "guided_kick"}),
    TspV2Config({"init": "multi_start_diverse", "candidate_graph": "alpha_1tree",
                 "local_search": "adaptive_depth", "paradigm": "ils", "perturbation": "standard_kick"}),
    TspV2Config({"init": "multi_start_diverse", "candidate_graph": "alpha_1tree",
                 "local_search": "adaptive_depth", "paradigm": "ils", "perturbation": "guided_kick"}),
]
SLATE_BY_ID = {c.config_id: c for c in TSP_V2_SLATE}


def _clean_code(raw: str) -> str:
    chunks = re.findall(r"```(?:python|py)?\s*\n(.*?)```", raw, re.S | re.I)
    text = (max(chunks, key=len) if chunks else raw).strip()
    return text


def _extract_func(raw: str) -> str:
    code = _clean_code(raw)
    tree = ast.parse(code)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "score_penalize_edges":
            seg = ast.get_source_segment(code, node)
            if seg:
                return seg.strip() + "\n"
    raise ValueError("missing def score_penalize_edges(...)")


def _probe_states() -> list[tuple[np.ndarray, ...]]:
    rng = np.random.default_rng(20261218)
    states = []
    for k in range(8):
        n = 60
        edge_len = rng.uniform(0.3, 2.8, n)
        alpha = rng.exponential(0.5, n) * (rng.random(n) > 0.45)
        ru = rng.integers(1, 16, n).astype(np.float64) / 15.0
        rv = rng.integers(1, 16, n).astype(np.float64) / 15.0
        dgap = np.full(n, float(rng.uniform(0.05, 0.9)))
        pen = rng.integers(0, 6, n).astype(np.float64)
        pen = pen / (1.0 + pen)
        prog = np.full(n, k / 7.0)
        stag = np.full(n, (k % 4) / 3.0)
        states.append((edge_len, alpha, ru, rv, dgap, pen, prog, stag))
    return states


_PROBES = _probe_states()


def behavior_signature(program: str) -> str:
    """Order-invariant top-cut ranking signature across fixed probe states."""
    fn = compile_tsp_v2_hook(program)
    picks = []
    for st in _PROBES:
        s = np.asarray(fn(*st), dtype=np.float64)
        if s.shape != (len(st[0]),) or not np.isfinite(s).all():
            raise ValueError("nonfinite or wrong shape on probe")
        low, high = float(s.min()), float(s.max())
        center = 0.5 * (low + high)
        scale = max(high - center, center - low)
        z = np.zeros_like(s) if scale <= 0.0 else np.round((s - center) / scale, 12)
        top8 = np.argsort(-z, kind="stable")[:8].tolist()
        picks.append(top8)
    return hashlib.sha256(json.dumps(picks).encode()).hexdigest()[:16]


def _load_api_key() -> str:
    env_path = ROOT / ".env"
    pairs = dict(line.split("=", 1) for line in env_path.read_text(encoding="utf-8-sig").splitlines() if "=" in line)
    return pairs["PARATERA_API_KEY"].strip().strip('"').strip("'")


class TspBilevelV2Run:
    def __init__(self, seed: int, total_cap: int = 60, outer_cap: int = 3):
        self.seed = int(seed)
        self.total_cap = int(total_cap)
        self.outer_cap = int(outer_cap)
        self.folder = V2_BASE / f"tsp-bilevel-v2-{self.seed}"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.cases = panel("tsp", "dev")
        self.base = read(OLD_BASE / "tsp-base.json")
        self.fail_streak = 0
        self.context = (
            "You are designing a math-guided TSP heuristic scoring rule inside a bilevel framework. "
            "Symmetric TSP Hamiltonian cycle minimizing total rounded Euclidean distance, target 150-6000 cities, "
            f"single-threaded warmed execution. Development (n, seconds) = {[(len(c[0]), c[3]) for c in self.cases]}. "
            f"Minimize mean cost ratio relative to classic lengths {self.base}. Lower score is better (< 1.0 beats classic).\n"
            "In ILS guided_kick mode, higher scores prioritize which tour edges to CUT during 3-cut/4-cut perturbations "
            "(protecting alpha=0 1-tree backbone edges while cutting high-alpha / long / poor-rank / under-explored edges). "
            "In GLS mode, higher scores prioritize which tour edge to penalize.\n"
            "CRITICAL MATHEMATICAL RULES:\n"
            "1. Only use numpy (`np`) vectorized ops; return a 1D float64 array of the exact same shape as `edge_len_norm`.\n"
            "2. NEVER multiply the whole expression by a state-wide scalar like `dual_gap_norm`, `iter_frac`, or `stag_ratio` "
            "(positive-factor degeneracy leaves argmax/ranking unchanged!). Instead combine state scalars with edge features via "
            "additive weights, thresholds (`np.maximum(alpha_norm - dual_gap_norm, 0.0)`), or nonlinear gating (`alpha_norm / (dual_gap_norm + 0.1)`).\n"
            "3. Keep execution ultra-fast (pure vectorized NumPy, no Python loops over n).\n"
        )

    def _call_llm(self, prompt: str, purpose: str, slot_idx: int) -> tuple[str | None, dict]:
        if (V2_BASE / "STOP").exists():
            raise SystemExit("STOP file detected")
        assert ENDPOINT == "https://llmapi.paratera.com/v1/chat/completions" and MODEL == "DeepSeek-V4.1-Flash"
        payload = {
            "model": MODEL,
            "temperature": 0.7,
            "max_tokens": 4096,
            "seed": (self.seed * 1009 + slot_idx) % 2147483647,
            "thinking": {"type": "disabled"},
            "messages": [{"role": "user", "content": self.context + "\n" + prompt}],
        }
        req_path = self.folder / f"{slot_idx:03d}-request.json"
        if not req_path.exists():
            req_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        key = _load_api_key()
        usage: dict[str, Any] = {}
        try:
            r = requests.post(
                ENDPOINT,
                headers={"Authorization": "Bearer " + key},
                json=payload,
                timeout=(10, 150),
                allow_redirects=False,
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
            usage.update(
                input_tokens=st.get("prompt_tokens"),
                output_tokens=st.get("completion_tokens"),
                served_model=body.get("model"),
            )
            if body.get("model") and "deepseek-v4.1-flash" not in body["model"].lower():
                (V2_BASE / "STOP").touch()
                raise ValueError("model mismatch")
            content = body["choices"][0]["message"]["content"]
            if not content:
                raise ValueError("empty response")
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

    def _eval_linux(self, cfg: TspV2Config, program: str, tag: str, cases=None, base=None) -> dict:
        ev_cases = self.cases if cases is None else cases
        ev_base = self.base[:len(ev_cases)] if base is None else base
        entry = {"engine": "bilevel_v2", "config": cfg.to_dict(), "program": program}
        t0 = time.perf_counter()
        rows = plinux.evaluate("tsp", entry, ev_cases, seed=141)
        costs = valid(ev_cases, rows)
        ratio = float(np.mean([c / b if c is not None else 10.0 for c, b in zip(costs, ev_base)]))
        completed = sum(1 for c in costs if c is not None)
        metrics = {
            "score": ratio,
            "completed": completed,
            "total_cases": len(ev_cases),
            "costs": costs,
            "mean_rounds": float(np.mean([r.get("rounds", 0) for r in rows])),
            "mean_kicks": float(np.mean([r.get("kicks", 0) for r in rows])),
            "wall_s": round(time.perf_counter() - t0, 3),
        }
        write(self.folder / f"{tag}.json", {"entry": entry, "metrics": metrics, "rows": rows})
        return metrics

    def _select_diverse_parents(self, archive: list[dict], active_cid: str) -> list[dict]:
        elig = [e for e in archive if e["config_id"] == active_cid]
        elig.sort(key=lambda e: (e["metrics"]["score"], e.get("attempt", 0)))
        seen = {}
        for e in elig:
            sig = e["behavior_sig"]
            if sig not in seen:
                seen[sig] = e
            if len(seen) >= 4:
                break
        return list(seen.values())

    def _inner_prompt(self, state: dict, active_cid: str, parents: list[dict], last_feedback: str) -> str:
        parent_str = "\n\n".join(
            f"--- Parent (score={p['metrics']['score']:.6f}, rounds={p['metrics']['mean_rounds']:.0f}, "
            f"behavior={p['behavior_sig'][:8]}, deg={p.get('degenerate', False)}) ---\n{p['program'].strip()}"
            for p in parents
        )
        recent = state["history"][-6:]
        return (
            f"Active macro solver config: {active_cid}\n"
            f"Signature: def score_penalize_edges({', '.join(ALPHA_FEATURES)}):\n"
            "All inputs are 1D float64 numpy arrays of length n (one per tour edge).\n"
            "Meanings:\n"
            "- edge_len_norm: edge length / (L_1T/n)\n"
            "- alpha_norm: Held-Karp 1-tree forced-edge excess alpha(e) / (L_1T/n); 0 means 1-tree backbone edge\n"
            "- alpha_rank_u, alpha_rank_v: directed alpha-candidate rank in (0, 1]; 1.0 means outside top-14 alpha candidates\n"
            "- dual_gap_norm: (incumbent_cost - L_1T) / (L_1T/n) (constant across edges in one call)\n"
            "- penalty_norm: kick_count / (1 + kick_count) in [0, 1)\n"
            "- iter_frac: time progress in [0, 1] (constant across edges in one call)\n"
            "- stag_ratio: stagnation progress in [0, 1] (constant across edges in one call)\n\n"
            f"Diverse top parents for {active_cid}:\n{parent_str}\n\n"
            f"Recent history: {json.dumps(recent)}\n"
            f"{last_feedback}\n"
            "Generate ONE strictly improved, novel Python function `score_penalize_edges(...)` that genuinely changes "
            "edge cut ranking (avoid pure positive-factor scaling or trivial constant offsets!). "
            "Think about combining alpha_norm excess, non-candidate rank spikes (alpha_rank_u + alpha_rank_v), "
            "edge_len_norm, and time/stagnation-modulated exploration via penalty_norm. "
            "Return ONLY a single ```python ... ``` code block containing `def score_penalize_edges(...)`."
        )

    def _outer_prompt(self, state: dict, diag: dict) -> str:
        sh_summary = [{k: v for k, v in row.items() if k in ("config_id", "score", "mean_rounds")} for row in state["sh"]]
        best_by_cfg = {}
        for e in state["archive"]:
            cid = e["config_id"]
            if cid not in best_by_cfg or e["metrics"]["score"] < best_by_cfg[cid]:
                best_by_cfg[cid] = round(e["metrics"]["score"], 6)
        return (
            "OUTER MACRO-SOLVER STAGNATION INTERVENTION.\n"
            f"Current active config: {state['active_config_id']}\n"
            f"Diagnostics: {json.dumps(diag)}\n"
            f"Screening results: {json.dumps(sh_summary)}\n"
            f"Best score per config so far: {json.dumps(best_by_cfg)}\n"
            f"Available config_ids: {json.dumps(list(SLATE_BY_ID.keys()))}\n"
            "Choose a DIFFERENT config_id from Available config_ids that unlocks higher search quality or better "
            "math-guided cut control (prefer guided_kick ILS configs where the inner rule can directly steer cuts, "
            "or switch local_search between two_or_opt and adaptive_depth).\n"
            "Respond with JSON inside ```json ... ``` containing keys: "
            "{\"target_config_id\": \"...\", \"reason\": \"...\"}."
        )

    def run(self) -> dict:
        plinux.BASE = V2_BASE
        plinux.stage()
        state_path = self.folder / "state.json"

        with exclusive_file_lock(self.folder / "run.lock"):
            ledger = BilevelBudgetLedger(
                self.folder / "budget.sqlite3",
                run_id=self.folder.name,
                stage=STAGE2,
                task="tsp",
                total_cap=self.total_cap,
                outer_cap=self.outer_cap,
            )
            ledger.reconcile_inflight()

            if state_path.exists():
                state = read(state_path)
            else:
                state = {"seed": self.seed, "sh": [], "archive": [], "history": [], "switches": [], "active_config_id": None}

            # Phase 0: Macro-paradigm screening (0 LLM calls)
            if not state["sh"]:
                print(f"[SEED {self.seed}] Phase 0: screening {len(TSP_V2_SLATE)} macro configs on dev...", flush=True)
                sh_rows = []
                # Round 1: screen all 8 on first 2 cases (fast), then top 4 on full 4 dev cases
                for idx, cfg in enumerate(TSP_V2_SLATE):
                    m2 = self._eval_linux(cfg, CLASSIC_TSP_V2_PROGRAM, f"sh-r1-{idx:02d}", cases=self.cases[:2], base=self.base[:2])
                    sh_rows.append({"config_id": cfg.config_id, "r1_score": m2["score"], "r1_rounds": m2["mean_rounds"]})
                sh_rows.sort(key=lambda r: r["r1_score"])
                # Always ensure at least top guided_kick config is included in round 2 full dev screening
                top4_ids = [r["config_id"] for r in sh_rows[:4]]
                guided_ids = [c.config_id for c in TSP_V2_SLATE if c.slots["perturbation"] == "guided_kick"]
                for gid in guided_ids:
                    if gid not in top4_ids:
                        top4_ids.append(gid)
                sh_full = []
                for idx, cid in enumerate(top4_ids):
                    cfg = SLATE_BY_ID[cid]
                    m_full = self._eval_linux(cfg, CLASSIC_TSP_V2_PROGRAM, f"sh-r2-{idx:02d}")
                    sig = behavior_signature(CLASSIC_TSP_V2_PROGRAM)
                    sh_full.append({"config_id": cid, "score": m_full["score"], "mean_rounds": m_full["mean_rounds"]})
                    state["archive"].append({
                        "attempt": 0,
                        "source": "sh_neutral",
                        "config_id": cid,
                        "program": CLASSIC_TSP_V2_PROGRAM,
                        "behavior_sig": sig,
                        "degenerate": False,
                        "metrics": m_full,
                    })
                    # Also seed Theorem B2 analytical rule for guided_kick configs (0 LLM calls, analytical prior!)
                    if cfg.slots["perturbation"] == "guided_kick":
                        m_b2 = self._eval_linux(cfg, THEOREM_B2_ANALYTICAL_PROGRAM, f"sh-r2-{idx:02d}-b2")
                        sig_b2 = behavior_signature(THEOREM_B2_ANALYTICAL_PROGRAM)
                        state["archive"].append({
                            "attempt": 0,
                            "source": "sh_theorem_b2",
                            "config_id": cid,
                            "program": THEOREM_B2_ANALYTICAL_PROGRAM,
                            "behavior_sig": sig_b2,
                            "degenerate": False,
                            "metrics": m_b2,
                        })
                # Pick active config preferring best score among configs where inner hook is active (guided_kick or gls),
                # unless an unguided config is strictly better by > 0.0015 (0.15%).
                sh_full.sort(key=lambda r: r["score"])
                best_overall = sh_full[0]
                hook_active = [r for r in sh_full if SLATE_BY_ID[r["config_id"]].slots["perturbation"] == "guided_kick" or SLATE_BY_ID[r["config_id"]].slots["paradigm"] == "gls"]
                best_hook = hook_active[0] if hook_active else best_overall
                chosen_cid = best_hook["config_id"] if best_hook["score"] <= best_overall["score"] + 0.0015 else best_overall["config_id"]
                state["sh"] = sh_full
                state["active_config_id"] = chosen_cid
                state["last_switch_attempt"] = 0
                write(state_path, state)
                print(f"[SEED {self.seed}] SH winner: {chosen_cid} (score={best_hook['score']:.6f}, best_overall={best_overall['score']:.6f})", flush=True)

            # Main Bilevel Loop (up to total_cap LLM calls)
            last_feedback = ""
            while ledger.snapshot()["total_remaining"] > 0 and not (V2_BASE / "STOP").exists():
                snap = ledger.snapshot()
                active_cid = state["active_config_id"]
                active_cfg = SLATE_BY_ID[active_cid]

                # Compute physical-request stagnation clock since best improvement on active config
                best_entry = min(state["archive"], key=lambda e: (e["metrics"]["score"], e.get("attempt", 0)))
                best_origin = max(best_entry.get("attempt", 0), state.get("last_switch_attempt", 0))
                phys_stag = sum(1 for h in state["history"] if h["attempt"] > best_origin)
                recent_dups = sum(1 for h in state["history"][-10:] if h["status"] in ("duplicate_source", "duplicate_behavior"))

                # Outer Stagnation Intervention Gate (guarded by total_remaining > 1)
                if (
                    phys_stag >= 10
                    and snap["outer_remaining"] > 0
                    and snap["total_remaining"] > 1
                ):
                    slot = ledger.reserve(purpose="outer_stagnation_intervention", problem="tsp", model=MODEL)
                    if slot is not None:
                        ledger.mark_sent(slot)
                        t0 = time.perf_counter()
                        diag = {
                            "physical_stagnation": phys_stag,
                            "recent_duplicates": recent_dups,
                            "best_score": round(best_entry["metrics"]["score"], 6),
                            "remaining_calls": snap["total_remaining"],
                        }
                        raw, usage = self._call_llm(self._outer_prompt(state, diag), "outer", slot.index)
                        if raw is None:
                            ledger.finish(slot, "failed", elapsed_seconds=time.perf_counter() - t0, **usage)
                            state["history"].append({"attempt": slot.index, "purpose": "outer", "status": "provider_error"})
                        else:
                            ledger.finish(slot, "response", response_text=raw, elapsed_seconds=time.perf_counter() - t0, **usage)
                            try:
                                m = re.search(r"\{.*\}", raw, re.S)
                                obj = json.loads(m.group(0)) if m else {}
                                target_cid = obj.get("target_config_id", "")
                                if target_cid not in SLATE_BY_ID or target_cid == active_cid:
                                    raise ValueError(f"invalid target_config_id: {target_cid}")
                                # Probe target config with current best program (or neutral if unseeded)
                                best_prog = best_entry["program"]
                                m_probe = self._eval_linux(SLATE_BY_ID[target_cid], best_prog, f"{slot.index:03d}-outer-eval")
                                sig = behavior_signature(best_prog)
                                state["archive"].append({
                                    "attempt": slot.index,
                                    "source": "outer_switch_probe",
                                    "config_id": target_cid,
                                    "program": best_prog,
                                    "behavior_sig": sig,
                                    "degenerate": False,
                                    "metrics": m_probe,
                                })
                                accepted = m_probe["score"] <= best_entry["metrics"]["score"] + 0.0020
                                state["switches"].append({
                                    "attempt": slot.index,
                                    "from": active_cid,
                                    "to": target_cid,
                                    "probe_score": m_probe["score"],
                                    "best_score": best_entry["metrics"]["score"],
                                    "accepted": accepted,
                                    "reason": str(obj.get("reason", ""))[:200],
                                })
                                if accepted:
                                    state["active_config_id"] = target_cid
                                state["last_switch_attempt"] = slot.index
                                state["history"].append({
                                    "attempt": slot.index, "purpose": "outer",
                                    "status": "switched" if accepted else "switch_rejected",
                                    "target": target_cid, "score": round(m_probe["score"], 6),
                                })
                                print(f"[SEED {self.seed}] #{slot.index:02d} OUTER -> {target_cid} score={m_probe['score']:.6f} accepted={accepted}", flush=True)
                            except Exception as exc:
                                state["last_switch_attempt"] = slot.index
                                state["history"].append({"attempt": slot.index, "purpose": "outer", "status": "outer_parse_error", "err": str(exc)[:160]})
                        write(state_path, state)
                        continue

                # Inner Rule Evolution Step
                slot = ledger.reserve(purpose="inner_evolve", problem="tsp", model=MODEL)
                if slot is None:
                    break
                ledger.mark_sent(slot)
                parents = self._select_diverse_parents(state["archive"], active_cid)
                prompt = self._inner_prompt(state, active_cid, parents, last_feedback)
                t0 = time.perf_counter()
                raw, usage = self._call_llm(prompt, "inner", slot.index)
                row: dict[str, Any] = {"attempt": slot.index, "purpose": "inner", "config_id": active_cid, "status": "provider_error"}
                if raw is None:
                    ledger.finish(slot, "failed", elapsed_seconds=time.perf_counter() - t0, **usage)
                    last_feedback = "Previous request failed due to transport error; propose a clean rule."
                else:
                    ledger.finish(slot, "response", response_text=raw, elapsed_seconds=time.perf_counter() - t0, **usage)
                    try:
                        prog = _extract_func(raw)
                        compile_tsp_v2_hook(prog)
                        seen_sources = {e["program"] for e in state["archive"] if e["config_id"] == active_cid}
                        if prog in seen_sources:
                            row["status"] = "duplicate_source"
                            last_feedback = "WARNING: Your previous rule was an exact duplicate of an already-evaluated rule. Propose a genuinely different mathematical trade-off!"
                        else:
                            sig = behavior_signature(prog)
                            deg_info = detect_common_factor_degeneracy("tsp", prog)
                            is_deg = bool(deg_info.get("has_degeneracy", False))
                            # Keep same-behavior challengers (don't discard!) but note novelty
                            seen_sigs = {e["behavior_sig"] for e in state["archive"] if e["config_id"] == active_cid}
                            novel_beh = sig not in seen_sigs
                            metrics = self._eval_linux(active_cfg, prog, f"{slot.index:03d}-inner-eval")
                            entry_rec = {
                                "attempt": slot.index,
                                "source": "inner_evolve",
                                "config_id": active_cid,
                                "program": prog,
                                "behavior_sig": sig,
                                "novel_behavior": novel_beh,
                                "degenerate": is_deg,
                                "metrics": metrics,
                            }
                            state["archive"].append(entry_rec)
                            row.update(
                                status="ok" if novel_beh else "ok_same_behavior",
                                score=round(metrics["score"], 6),
                                rounds=round(metrics["mean_rounds"], 1),
                                degenerate=is_deg,
                                behavior_sig=sig[:8],
                            )
                            if is_deg:
                                last_feedback = (
                                    f"NOTE: Your last rule (score={metrics['score']:.6f}) exhibited positive-factor degeneracy "
                                    f"({'; '.join(deg_info.get('warnings', []))}). Avoid multiplying the full score by state-wide constants; "
                                    "use edge-level thresholds or additive trade-offs instead."
                                )
                            elif not novel_beh:
                                last_feedback = (
                                    f"NOTE: Your last rule (score={metrics['score']:.6f}) matched an existing top-cut ranking class "
                                    "on probe states. Try a stronger change in how alpha_norm, alpha_rank_u/v, and penalty_norm interact."
                                )
                            else:
                                last_feedback = f"Last rule achieved score={metrics['score']:.6f} (novel behavior class, {metrics['mean_rounds']:.0f} rounds)."
                    except Exception as exc:
                        row.update(status="invalid", err=str(exc)[:200])
                        last_feedback = f"ERROR in previous rule: {str(exc)[:180]}. Return a valid vectorized `def score_penalize_edges(...)`."

                state["history"].append(row)
                write(state_path, state)
                print(f"[SEED {self.seed}] #{slot.index:02d} {row['status']:18s} score={row.get('score')} cfg={active_cid.split('__')[-1]}", flush=True)

            # Selection phase on balanced selection panel (150, 200, 500, 1000) -> freeze winner.json
            return self.select_winner(state)

    def select_winner(self, state: dict) -> dict:
        winner_path = self.folder / "winner.json"
        if winner_path.exists():
            return read(winner_path)
        plinux.BASE = V2_BASE
        plinux.stage()
        sel_panel = balanced_cases("tsp", "select")  # 8 balanced cases: 150, 200, 500, 1000
        # Deduplicate archive by (config_id, behavior_sig), pick top 6 by dev score
        ranked = sorted(state["archive"], key=lambda e: (e["metrics"]["score"], e.get("attempt", 0)))
        slate = []
        seen_keys = set()
        for e in ranked:
            k = (e["config_id"], e["behavior_sig"])
            if k not in seen_keys:
                seen_keys.add(k)
                slate.append(e)
            if len(slate) >= 6:
                break

        # Evaluate classic baseline once on balanced selection panel for ratio normalization
        base_path = V2_BASE / "tsp-select-classic.json"
        if base_path.exists():
            base_costs = read(base_path)["costs"]
        else:
            c_rows = plinux.evaluate("tsp", {}, sel_panel, seed=141)
            base_costs = valid(sel_panel, c_rows)
            write(base_path, {"costs": base_costs, "rows": c_rows})

        sel_rows = []
        for idx, e in enumerate(slate):
            cfg = SLATE_BY_ID[e["config_id"]]
            m = self._eval_linux(cfg, e["program"], f"select-{idx:02d}", cases=sel_panel, base=base_costs)
            sel_rows.append({
                "index": idx,
                "attempt": e.get("attempt", 0),
                "source": e.get("source"),
                "config_id": e["config_id"],
                "behavior_sig": e["behavior_sig"],
                "degenerate": e.get("degenerate", False),
                "dev_score": e["metrics"]["score"],
                "select_score": m["score"],
                "select_costs": m["costs"],
                "entry": {"engine": "bilevel_v2", "config": cfg.to_dict(), "program": e["program"]},
            })
            print(f"[SEED {self.seed}] SELECT #{idx} dev={e['metrics']['score']:.6f} sel={m['score']:.6f} cfg={e['config_id']}", flush=True)

        sel_rows.sort(key=lambda r: (r["select_score"], r["attempt"]))
        best = sel_rows[0]
        payload = {"seed": self.seed, "winner": best, "selection_table": sel_rows}
        write(winner_path, payload)
        print(f"[SEED {self.seed}] FROZEN WINNER: attempt={best['attempt']} sel_score={best['select_score']:.6f} cfg={best['config_id']}", flush=True)
        return payload


if __name__ == "__main__":
    import sys
    seeds = [int(x) for x in sys.argv[1:]] if len(sys.argv) > 1 else list(SEEDS)
    for sd in seeds:
        TspBilevelV2Run(sd).run()
