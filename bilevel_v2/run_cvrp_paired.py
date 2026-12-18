"""3-seed from-scratch same-model (DeepSeek-V4.1-Flash) CVRP bilevel v2 search using compiled Numba kernels."""
from __future__ import annotations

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
from decision.data import balanced_cases, valid
from paired import linux as plinux
from paired.protocol import BASE as OLD_BASE, ROOT, SEEDS, panel, read, write
from tools.run_quality_evolution import ENDPOINT, MODEL

from .cvrp_fast import CLASSIC_RECREATE_WEIGHTS, DEFAULT_RUIN_WEIGHTS, MATH_RECREATE_WEIGHTS

V2_BASE = ROOT.parent / "bilevel-v2-evidence"

# 6 compiled macro CVRP schedules spanning adaptive/always, pulse, and long-route compact degree
CVRP_V2_SLATE = [
    {"config_id": "cvrpv2__adaptive__nopulse__deg16", "mode": "adaptive", "pulse": False, "use_finish": True, "long_route_adapt": True, "long_route_degree": 16},
    {"config_id": "cvrpv2__adaptive__pulse__deg16", "mode": "adaptive", "pulse": True, "use_finish": True, "long_route_adapt": True, "long_route_degree": 16},
    {"config_id": "cvrpv2__adaptive__nopulse__deg12", "mode": "adaptive", "pulse": False, "use_finish": True, "long_route_adapt": True, "long_route_degree": 12},
    {"config_id": "cvrpv2__adaptive__pulse__deg12", "mode": "adaptive", "pulse": True, "use_finish": True, "long_route_adapt": True, "long_route_degree": 12},
    {"config_id": "cvrpv2__always__nopulse__deg16", "mode": "always", "pulse": False, "use_finish": True, "long_route_adapt": True, "long_route_degree": 16},
    {"config_id": "cvrpv2__always__pulse__deg16", "mode": "always", "pulse": True, "use_finish": True, "long_route_adapt": True, "long_route_degree": 16},
]
CVRP_SLATE_BY_ID = {c["config_id"]: c for c in CVRP_V2_SLATE}

# Analytical prior rule (Theorem A2 linear projection) + neutral classic baseline
NEUTRAL_SPEC_PARAMS = {
    "ruin_weights": [0.0] * 10,
    "recreate_weights": list(CLASSIC_RECREATE_WEIGHTS),
    "early_rounds": 6,
    "stag_period": 20,
    "stag_burst": 4,
}
THEOREM_A2_PARAMS = {
    "ruin_weights": list(DEFAULT_RUIN_WEIGHTS),
    "recreate_weights": list(MATH_RECREATE_WEIGHTS),
    "early_rounds": 6,
    "stag_period": 20,
    "stag_burst": 4,
}


def _load_api_key() -> str:
    env_path = ROOT / ".env"
    pairs = dict(line.split("=", 1) for line in env_path.read_text(encoding="utf-8-sig").splitlines() if "=" in line)
    return pairs["PARATERA_API_KEY"].strip().strip('"').strip("'")


def _validate_params(obj: dict) -> dict:
    rw = obj.get("ruin_weights")
    iw = obj.get("recreate_weights")
    if not isinstance(rw, list) or len(rw) != 10:
        raise ValueError("ruin_weights must be a list of 10 finite floats")
    if not isinstance(iw, list) or len(iw) != 9:
        raise ValueError("recreate_weights must be a list of 9 finite floats")
    rw_f = [float(x) for x in rw]
    iw_f = [float(x) for x in iw]
    if not all(np.isfinite(rw_f)) or not all(np.isfinite(iw_f)):
        raise ValueError("nonfinite weight")
    # Guard against exploding weights
    if max(abs(x) for x in rw_f) > 20.0 or max(abs(x) for x in iw_f) > 20.0:
        raise ValueError("weights out of [-20, 20] range")
    # Ensure recreate maintains negative delta_len preference (iw[0] < 0) so repair doesn't degenerate
    if iw_f[0] >= -0.05:
        raise ValueError("recreate_weights[0] (delta_len_norm) must be <= -0.05")
    early = int(np.clip(int(obj.get("early_rounds", 6)), 1, 30))
    period = int(np.clip(int(obj.get("stag_period", 20)), 6, 60))
    burst = int(np.clip(int(obj.get("stag_burst", 4)), 1, min(12, period - 1)))
    return {
        "ruin_weights": [round(x, 4) for x in rw_f],
        "recreate_weights": [round(x, 4) for x in iw_f],
        "early_rounds": early,
        "stag_period": period,
        "stag_burst": burst,
    }


def _param_sig(params: dict) -> str:
    # Scale-invariant direction signature of ruin + recreate weight vectors + cadence
    rw = np.asarray(params["ruin_weights"], dtype=np.float64)
    iw = np.asarray(params["recreate_weights"], dtype=np.float64)
    rw_n = np.round(rw / max(1e-9, float(np.linalg.norm(rw))), 2).tolist()
    iw_n = np.round(iw / max(1e-9, float(np.linalg.norm(iw))), 2).tolist()
    key = {"rw": rw_n, "iw": iw_n, "e": params["early_rounds"] // 3, "p": params["stag_period"] // 6, "b": params["stag_burst"] // 2}
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:16]


class CvrpBilevelV2Run:
    def __init__(self, seed: int, total_cap: int = 40, outer_cap: int = 3):
        self.seed = int(seed)
        self.total_cap = int(total_cap)
        self.outer_cap = int(outer_cap)
        self.folder = V2_BASE / f"cvrp-bilevel-v2-{self.seed}"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.cases = panel("cvrp", "dev")
        self.base = read(OLD_BASE / "cvrp-base.json")
        self.fail_streak = 0
        self.context = (
            "You are evolving compiled Numba mathematical ruin & recreate scoring parameters for free-fleet CVRP "
            "inside a bilevel automatic design framework (minimizing rounded Euclidean total distance across 150-6000 customers).\n"
            f"Development (n, seconds) = {[(len(c[0]) - 1, c[3]) for c in self.cases]}. Minimize mean ratio vs classic lengths {self.base}.\n"
            "Score < 1.0 beats classic SISR! Lower is strictly better.\n"
            "Parameters to return in JSON:\n"
            "- `ruin_weights` (list of 10 floats in [-20, 20]): weights for [radial_norm, removal_saving_norm, route_detour_norm, "
            "route_angular_detour_norm, route_shell_excess, route_slack_norm, scale_m_norm, fleet_rho_q, iter_frac, stag_ratio]. "
            "NOTE: last 4 features are constant across customers in one round (keep weights 6..9 = 0.0 to avoid offset degeneracy!). "
            "Higher score selects anchor customer for string ruin.\n"
            "- `recreate_weights` (list of 9 floats in [-20, 20]): weights for [delta_len_norm, regret2_norm, marginal_detour_norm, "
            "radius_increase_norm, radial_norm, after_load_frac, overload_frac, is_new_route, fleet_slack_frac]. "
            "NOTE: index 0 (delta_len_norm) MUST be <= -0.05 (shorter insertion delta is better); index 1 (regret2_norm) typically positive ~0.5-1.2; "
            "index 3 (radius_increase_norm) & index 7 (is_new_route) control radial shell shaping & route opening; index 8 (fleet_slack_frac) is constant (keep 0.0).\n"
            "- `early_rounds` (int 1..30): initial rounds using math guidance.\n"
            "- `stag_period` (int 6..60) & `stag_burst` (int 1..12): stagnation interval & burst length for math-guided escape.\n"
        )

    def _call_llm(self, prompt: str, slot_idx: int) -> tuple[str | None, dict]:
        if (V2_BASE / "STOP").exists():
            raise SystemExit("STOP file detected")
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
            r = requests.post(ENDPOINT, headers={"Authorization": "Bearer " + key}, json=payload, timeout=(10, 150), allow_redirects=False)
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

    def _eval_linux(self, cfg: dict, params: dict, tag: str, cases=None, base=None) -> dict:
        ev_cases = self.cases if cases is None else cases
        ev_base = self.base[:len(ev_cases)] if base is None else base
        spec = {k: v for k, v in cfg.items() if k != "config_id"}
        spec.update(params)
        entry = {"engine": "bilevel_v2", "spec": spec}
        t0 = time.perf_counter()
        rows = plinux.evaluate("cvrp", entry, ev_cases, seed=141)
        costs = valid(ev_cases, rows)
        ratio = float(np.mean([c / b if c is not None else 10.0 for c, b in zip(costs, ev_base)]))
        completed = sum(1 for c in costs if c is not None)
        metrics = {
            "score": ratio,
            "completed": completed,
            "total_cases": len(ev_cases),
            "costs": costs,
            "mean_rounds": float(np.mean([r.get("rounds", 0) for r in rows])),
            "wall_s": round(time.perf_counter() - t0, 3),
        }
        write(self.folder / f"{tag}.json", {"entry": entry, "metrics": metrics, "rows": rows})
        return metrics

    def run(self) -> dict:
        plinux.BASE = V2_BASE
        plinux.stage()
        state_path = self.folder / "state.json"

        with exclusive_file_lock(self.folder / "run.lock"):
            ledger = BilevelBudgetLedger(
                self.folder / "budget.sqlite3", run_id=self.folder.name,
                stage=STAGE2, task="cvrp", total_cap=self.total_cap, outer_cap=self.outer_cap,
            )
            ledger.reconcile_inflight()
            state = read(state_path) if state_path.exists() else {
                "seed": self.seed, "sh": [], "archive": [], "history": [], "switches": [], "active_config_id": None,
            }

            if not state["sh"]:
                print(f"[CVRP-V2 {self.seed}] Phase 0: screening {len(CVRP_V2_SLATE)} compiled macro schedules...", flush=True)
                sh_rows = []
                for idx, cfg in enumerate(CVRP_V2_SLATE):
                    m = self._eval_linux(cfg, THEOREM_A2_PARAMS, f"sh-{idx:02d}")
                    sig = _param_sig(THEOREM_A2_PARAMS)
                    sh_rows.append({"config_id": cfg["config_id"], "score": m["score"], "mean_rounds": m["mean_rounds"]})
                    state["archive"].append({
                        "attempt": 0, "source": "sh_theorem_a2", "config_id": cfg["config_id"],
                        "params": THEOREM_A2_PARAMS, "behavior_sig": sig, "metrics": m,
                    })
                sh_rows.sort(key=lambda r: r["score"])
                state["sh"] = sh_rows
                state["active_config_id"] = sh_rows[0]["config_id"]
                state["last_switch_attempt"] = 0
                write(state_path, state)
                print(f"[CVRP-V2 {self.seed}] SH winner: {sh_rows[0]['config_id']} score={sh_rows[0]['score']:.6f}", flush=True)

            last_fb = ""
            while ledger.snapshot()["total_remaining"] > 0 and not (V2_BASE / "STOP").exists():
                snap = ledger.snapshot()
                active_cid = state["active_config_id"]
                active_cfg = CVRP_SLATE_BY_ID[active_cid]
                best_e = min(state["archive"], key=lambda e: (e["metrics"]["score"], e.get("attempt", 0)))
                origin = max(best_e.get("attempt", 0), state.get("last_switch_attempt", 0))
                phys_stag = sum(1 for h in state["history"] if h["attempt"] > origin)

                if phys_stag >= 8 and snap["outer_remaining"] > 0 and snap["total_remaining"] > 1:
                    slot = ledger.reserve(purpose="outer_stagnation_intervention", problem="cvrp", model=MODEL)
                    if slot is not None:
                        ledger.mark_sent(slot)
                        t0 = time.perf_counter()
                        prompt = (
                            f"OUTER CVRP SCHEDULE SWITCH. Active={active_cid}, stag={phys_stag}, best={best_e['metrics']['score']:.6f}.\n"
                            f"Screening: {json.dumps(state['sh'])}\n"
                            f"Available config_ids: {json.dumps(list(CVRP_SLATE_BY_ID.keys()))}\n"
                            "Choose a DIFFERENT config_id. Return JSON: {\"target_config_id\": \"...\", \"reason\": \"...\"}"
                        )
                        raw, usage = self._call_llm(prompt, slot.index)
                        if raw is None:
                            ledger.finish(slot, "failed", elapsed_seconds=time.perf_counter() - t0, **usage)
                            state["history"].append({"attempt": slot.index, "purpose": "outer", "status": "provider_error"})
                        else:
                            ledger.finish(slot, "response", response_text=raw, elapsed_seconds=time.perf_counter() - t0, **usage)
                            try:
                                m_re = re.search(r"\{.*\}", raw, re.S)
                                obj = json.loads(m_re.group(0)) if m_re else {}
                                tcid = obj.get("target_config_id", "")
                                if tcid not in CVRP_SLATE_BY_ID or tcid == active_cid:
                                    raise ValueError("invalid target_config_id")
                                m_p = self._eval_linux(CVRP_SLATE_BY_ID[tcid], best_e["params"], f"{slot.index:03d}-outer")
                                state["archive"].append({
                                    "attempt": slot.index, "source": "outer_switch", "config_id": tcid,
                                    "params": best_e["params"], "behavior_sig": best_e["behavior_sig"], "metrics": m_p,
                                })
                                acc = m_p["score"] <= best_e["metrics"]["score"] + 0.002
                                state["switches"].append({"attempt": slot.index, "from": active_cid, "to": tcid, "score": m_p["score"], "accepted": acc})
                                if acc:
                                    state["active_config_id"] = tcid
                                state["last_switch_attempt"] = slot.index
                                state["history"].append({"attempt": slot.index, "purpose": "outer", "status": "switched" if acc else "rejected", "target": tcid, "score": round(m_p["score"], 6)})
                                print(f"[CVRP-V2 {self.seed}] #{slot.index:02d} OUTER -> {tcid} score={m_p['score']:.6f} acc={acc}", flush=True)
                            except Exception as exc:
                                state["last_switch_attempt"] = slot.index
                                state["history"].append({"attempt": slot.index, "purpose": "outer", "status": "parse_err", "err": str(exc)[:140]})
                        write(state_path, state)
                        continue

                slot = ledger.reserve(purpose="inner_evolve", problem="cvrp", model=MODEL)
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
                p_txt = "\n".join(
                    f"- score={p['metrics']['score']:.6f}, rounds={p['metrics']['mean_rounds']:.0f}, params={json.dumps(p['params'])}"
                    for p in parents
                )
                prompt = (
                    f"Active compiled CVRP config: {active_cid}\nDiverse top parents:\n{p_txt}\n\n"
                    f"Recent history: {json.dumps(state['history'][-6:])}\n{last_fb}\n"
                    "Propose ONE strictly improved JSON parameter object (keys: ruin_weights, recreate_weights, early_rounds, stag_period, stag_burst). "
                    "Explore radial shell excess, angular detour, removal saving, regret2 vs delta_len balance, radius_increase, overload/after_load trade-offs, and stagnation cadence. "
                    "Return ONLY ```json ... ```."
                )
                t0 = time.perf_counter()
                raw, usage = self._call_llm(prompt, slot.index)
                row: dict[str, Any] = {"attempt": slot.index, "purpose": "inner", "config_id": active_cid, "status": "provider_error"}
                if raw is None:
                    ledger.finish(slot, "failed", elapsed_seconds=time.perf_counter() - t0, **usage)
                    last_fb = "Transport error; retry."
                else:
                    ledger.finish(slot, "response", response_text=raw, elapsed_seconds=time.perf_counter() - t0, **usage)
                    try:
                        m_re = re.search(r"\{.*\}", raw, re.S)
                        obj = json.loads(m_re.group(0)) if m_re else {}
                        params = _validate_params(obj)
                        if any(e["params"] == params and e["config_id"] == active_cid for e in state["archive"]):
                            row["status"] = "duplicate_source"
                            last_fb = "Duplicate parameters! Propose a distinct trade-off."
                        else:
                            sig = _param_sig(params)
                            m = self._eval_linux(active_cfg, params, f"{slot.index:03d}-inner")
                            state["archive"].append({
                                "attempt": slot.index, "source": "inner", "config_id": active_cid,
                                "params": params, "behavior_sig": sig, "metrics": m,
                            })
                            row.update(status="ok", score=round(m["score"], 6), rounds=round(m["mean_rounds"], 1))
                            last_fb = f"Last candidate achieved score={m['score']:.6f} ({m['mean_rounds']:.0f} rounds)."
                    except Exception as exc:
                        row.update(status="invalid", err=str(exc)[:180])
                        last_fb = f"ERROR: {str(exc)[:180]}"
                state["history"].append(row)
                write(state_path, state)
                print(f"[CVRP-V2 {self.seed}] #{slot.index:02d} {row['status']:16s} score={row.get('score')}", flush=True)

            if ledger.snapshot()["total_remaining"] > 0 or (V2_BASE / "STOP").exists():
                return {"seed": self.seed, "incomplete": True, "remaining": ledger.snapshot()["total_remaining"]}
            return self.select_winner(state)

    def select_winner(self, state: dict) -> dict:
        wpath = self.folder / "winner.json"
        if wpath.exists():
            return read(wpath)
        plinux.BASE = V2_BASE
        plinux.stage()
        full_sel = balanced_cases("cvrp", "select")  # 32 cases: 4 sizes x 2 geom x 2 depot x 2 cap(48,160)
        # Latin-square stratified 16-case subset balancing BOTH capacities 48 and 160 across every size/geom/depot
        sel_panel = [full_sel[i] for i in range(len(full_sel)) if (i % 2) == ((i // 2) % 2)]
        base_path = V2_BASE / "cvrp-select16-classic.json"
        if base_path.exists():
            base_costs = read(base_path)["costs"]
        else:
            c_rows = plinux.evaluate("cvrp", {}, sel_panel, seed=141)
            base_costs = valid(sel_panel, c_rows)
            write(base_path, {"costs": base_costs, "rows": c_rows})

        ranked = sorted(state["archive"], key=lambda e: (e["metrics"]["score"], e.get("attempt", 0)))
        slate, seen = [], set()
        for e in ranked:
            k = (e["config_id"], e["behavior_sig"])
            if k not in seen:
                seen.add(k)
                slate.append(e)
            if len(slate) >= 6:
                break

        sel_rows = []
        for idx, e in enumerate(slate):
            cfg = CVRP_SLATE_BY_ID[e["config_id"]]
            m = self._eval_linux(cfg, e["params"], f"select-{idx:02d}", cases=sel_panel, base=base_costs)
            spec = {k: v for k, v in cfg.items() if k != "config_id"}
            spec.update(e["params"])
            sel_rows.append({
                "index": idx, "attempt": e.get("attempt", 0), "config_id": e["config_id"],
                "dev_score": e["metrics"]["score"], "select_score": m["score"], "completed": m["completed"],
                "entry": {"engine": "bilevel_v2", "spec": spec},
            })
            print(f"[CVRP-V2 {self.seed}] SELECT #{idx} dev={e['metrics']['score']:.6f} sel={m['score']:.6f}", flush=True)
        sel_rows.sort(key=lambda r: (r["select_score"], r["attempt"]))
        best = sel_rows[0]
        payload = {"seed": self.seed, "winner": best, "selection_table": sel_rows}
        write(wpath, payload)
        print(f"[CVRP-V2 {self.seed}] FROZEN WINNER: attempt={best['attempt']} sel={best['select_score']:.6f} cfg={best['config_id']}", flush=True)
        return payload


if __name__ == "__main__":
    import sys
    cap = int(sys.argv[1]) if len(sys.argv) > 1 else 40
    for sd in SEEDS:
        CvrpBilevelV2Run(sd, total_cap=cap).run()
