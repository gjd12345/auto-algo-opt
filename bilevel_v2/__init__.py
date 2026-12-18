"""Bilevel v2 extended solver engine (TSP macro-paradigm + math-guided ILS, CVRP compiled fast engine)."""
from __future__ import annotations

from time import perf_counter
from typing import Any

import numpy as np

from finalbench.pilot import matrix

from .cvrp_fast import solve_cvrp_v2, warm_cvrp_v2
from .tsp_solver import compile_tsp_v2_hook, solve_tsp_v2
from .tsp_space import TspV2Config, default_math_ils_config


def _warm_tsp(cfg: TspV2Config, hook, seed: int) -> None:
    rng = np.random.default_rng(141)
    xy = rng.integers(0, 1001, (36, 2)).tolist()
    d = matrix(xy)
    # Never expire during warmup so every Numba kernel (incl. 3-opt & kicks) compiles upfront.
    solve_tsp_v2(d, config=cfg, program=hook, seed=seed, time_budget_ms=None, max_iterations=4)


def evaluate(task: str, entry: dict[str, Any], cases, seed: int = 141) -> list[dict[str, Any]]:
    """Sandbox entrypoint for paired/linux.py (`engine == 'bilevel_v2'`)."""
    cases = list(cases)
    if not cases:
        return []
    if task == "tsp":
        try:
            raw_cfg = entry.get("config") or entry.get("solver_config")
            cfg = default_math_ils_config() if raw_cfg is None else (
                raw_cfg if isinstance(raw_cfg, TspV2Config) else TspV2Config.from_dict(raw_cfg)
            )
            hook = compile_tsp_v2_hook(entry.get("program"))
            _warm_tsp(cfg, hook, seed)
        except Exception as exc:
            return [{"solution": None, "elapsed": 0.0, "error": f"warmup {type(exc).__name__}: {str(exc)[:240]}"}
                    for _ in cases]
        out = []
        max_it = int(entry.get("max_iterations", 100000))
        for case in cases:
            xy, _w, _q, seconds = case
            t0 = perf_counter()
            try:
                d = matrix(xy)
                rem_ms = max(0.0, (float(seconds) - (perf_counter() - t0)) * 1000.0)
                sol, info = solve_tsp_v2(
                    d, config=cfg, program=hook, seed=seed,
                    time_budget_ms=rem_ms, max_iterations=max_it,
                )
                row = {
                    "solution": sol,
                    "elapsed": float(perf_counter() - t0),
                    "rounds": int(info["iterations_completed"]),
                    "kicks": int(info.get("kicks", 0)),
                    "ls_moves": int(info.get("ls_moves", 0)),
                    "improvements": int(info.get("improvements", 0)),
                    "three_opt_triggers": int(info.get("three_opt_triggers", 0)),
                    "init_cost": float(info.get("init_cost", 0.0)),
                    "first_ls_cost": float(info.get("first_ls_cost", 0.0)),
                    "alpha_time_s": float(info.get("alpha_time_s", 0.0)),
                    "init_time_s": float(info.get("init_time_s", 0.0)),
                    "search_time_s": float(info.get("search_time_s", 0.0)),
                    "config_id": info.get("config_id", cfg.config_id),
                }
                out.append(row)
            except Exception as exc:
                out.append({"solution": None, "elapsed": float(perf_counter() - t0),
                            "error": f"{type(exc).__name__}: {str(exc)[:240]}"})
        return out

    if task == "cvrp":
        spec = dict(entry.get("spec") or {})
        try:
            warm_finish = any(len(c[0]) <= 211 for c in cases)
            warm_cvrp_v2(spec, seed=seed, warm_finish=warm_finish)
        except Exception as exc:
            return [{"solution": None, "elapsed": 0.0, "error": f"warmup {type(exc).__name__}: {str(exc)[:240]}"}
                    for _ in cases]
        out = []
        max_it = int(entry.get("max_iterations", 1000))
        for case in cases:
            xy, w, q, seconds = case
            t0 = perf_counter()
            try:
                d = matrix(xy)
                rem_ms = max(0.0, (float(seconds) - (perf_counter() - t0)) * 1000.0)
                sol, info = solve_cvrp_v2(
                    d, np.asarray(w, dtype=np.float64), float(q),
                    spec=spec, seed=seed, time_budget_ms=rem_ms, max_iterations=max_it,
                )
                row = {
                    "solution": sol,
                    "elapsed": float(perf_counter() - t0),
                    "rounds": int(info["iterations_completed"]),
                    "main_seconds": float(info["main_seconds"]),
                    "initial": info["initial"],
                    "improvements": int(info["improvements"]),
                    "active": int(info["active"]),
                    "calls": int(info["calls"]),
                    "degree": int(info["degree"]),
                    "scoring": info["scoring"],
                    "terminal": info["terminal"],
                }
                out.append(row)
            except Exception as exc:
                out.append({"solution": None, "elapsed": float(perf_counter() - t0),
                            "error": f"{type(exc).__name__}: {str(exc)[:240]}"})
        return out

    raise ValueError(f"unsupported bilevel_v2 task: {task}")
