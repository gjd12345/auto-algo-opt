"""Compiled Numba-accelerated math-guided CVRP v2 solver with phased scheduling and long-route adaptation."""
from __future__ import annotations

import json
from pathlib import Path
from time import perf_counter as clock
from typing import Any

import numpy as np
from numba import njit

from agent_skill_loop.interface_design import _sisr_v2_kernels as kernels
from agent_skill_loop.interface_design import cvrp_sisr_v2 as cv
from decision.vehicle import _action, _finish
from finalbench.pilot import matrix


# Default mathematical feature weights (derived from Theorem A2 / verified bilevel math rules):
# Ruin features (10): radial, saving, detour, angular, shell, slack, scale_m, rho_q, iter_frac, stag
DEFAULT_RUIN_WEIGHTS = (0.0, 1.8, -1.2, 0.0, -1.1, 0.0, 0.0, 0.0, 0.0, 0.0)
# Recreate features (9): delta, regret2, marginal_detour, radius_inc, radial, after_load, overload, is_new, fleet_slack
CLASSIC_RECREATE_WEIGHTS = (-1.0, 0.7, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
MATH_RECREATE_WEIGHTS = (-1.0, 0.7, 0.0, 1.7, 0.0, -0.3, 0.0, 0.4, 0.0)


@njit(nogil=True)
def _pick_weighted(f: np.ndarray, destinations: np.ndarray, n: int, loads: np.ndarray,
                   penalty: float, w_vec: np.ndarray, scores: np.ndarray) -> int:
    low, high = np.inf, -np.inf
    for j in range(n):
        v = (
            w_vec[0] * f[j, 0] + w_vec[1] * f[j, 1] + w_vec[2] * f[j, 2]
            + w_vec[3] * f[j, 3] + w_vec[4] * f[j, 4] + w_vec[5] * f[j, 5]
            + w_vec[6] * f[j, 6] + w_vec[7] * f[j, 7] + w_vec[8] * f[j, 8]
        )
        added = f[j, 6] - max(0.0, loads[destinations[j]] - 1.0)
        v -= penalty * added
        if not np.isfinite(v):
            raise ValueError("nonfinite repair score")
        scores[j] = v
        if v < low:
            low = v
        if v > high:
            high = v
    center = 0.5 * low + 0.5 * high
    scale = max(high - center, center - low)
    if scale == 0.0:
        return 0
    best = -np.inf
    choice = 0
    for j in range(n):
        z = (scores[j] - center) / scale
        val = np.rint(z * 1.0e12) / 1.0e12
        if val > best:
            best, choice = val, j
    return choice


@njit(nogil=True)
def _repair_weighted(matrix_r, sizes, touched, loads, outer, count, pending, d, weights,
                     radii, penalty, w_vec):
    q, slots = len(pending), len(sizes)
    alive = np.ones(q, dtype=np.bool_)
    deltas = np.empty((q, slots))
    positions = np.empty((q, slots), dtype=np.int64)
    features = np.empty((4 * q, 9))
    customers = np.empty(4 * q, dtype=np.int64)
    destinations = np.empty(4 * q, dtype=np.int64)
    scores = np.empty(4 * q)
    singleton = 2.0 * d[0, pending]
    for dst in range(count):
        kernels.refresh_insertions(d, weights, pending, alive, matrix_r[dst, :sizes[dst]],
                                   loads[dst], dst, kernels.MAX_LOAD, deltas, positions)
    total = 0
    start_count = count
    for step in range(q):
        n = kernels.insertion_actions(deltas, alive, pending, singleton, loads, outer,
                                      weights, radii, count, 0, penalty, features,
                                      customers, destinations)
        if not n:
            raise ValueError("no permitted repair")
        total += n
        chosen = _pick_weighted(features, destinations, n, loads, penalty, w_vec, scores)
        idx, dst = customers[chosen], destinations[chosen]
        u = pending[idx]
        alive[idx] = False
        if dst == count:
            count += 1
            pos = 0
        else:
            pos = positions[idx, dst]
            for k in range(sizes[dst], pos, -1):
                matrix_r[dst, k] = matrix_r[dst, k - 1]
        matrix_r[dst, pos] = u
        sizes[dst] += 1
        touched[dst] = True
        loads[dst] += weights[u]
        outer[dst] = max(outer[dst], radii[u])
        if step + 1 < q:
            kernels.refresh_insertions(d, weights, pending, alive, matrix_r[dst, :sizes[dst]],
                                       loads[dst], dst, kernels.MAX_LOAD, deltas, positions)
    return count, total


def fast_recreate_weighted(routes, removed, dirty, d, weights, radii, penalty, w_vec: np.ndarray):
    q, start = len(removed), len(routes)
    if not q:
        return 0, 0
    slots = start + q + 1
    matrix_r = np.empty((slots, max(map(len, routes), default=0) + q), dtype=np.int64)
    sizes = np.zeros(slots, dtype=np.int64)
    loads, outer = np.zeros(slots), np.zeros(slots)
    touched = np.zeros(slots, dtype=np.bool_)
    for j, row in enumerate(routes):
        sizes[j] = len(row)
        seq = matrix_r[j, :len(row)]
        seq[:] = row
        loads[j], outer[j] = weights[seq].sum(), radii[seq].max()
    count, total = _repair_weighted(
        matrix_r, sizes, touched, loads, outer, start,
        np.asarray(removed, dtype=np.int64), d, weights, radii,
        float(penalty), w_vec,
    )
    edits = [(int(j), matrix_r[j, :sizes[j]].tolist()) for j in np.flatnonzero(touched)]
    for j, row in edits:
        if j < start:
            routes[j] = row
        else:
            routes.append(row)
        dirty.add(j)
    return count - start, total


def _load_default_finish_policy() -> dict | None:
    path = Path(__file__).resolve().parents[1] / "docs/heuristic-design-research/plans/pathwise.json"
    if not path.exists():
        return None
    return json.loads(path.read_bytes())["candidate"]["finish"]


class _CvrpV2Controller:
    def __init__(self, spec: dict[str, Any], stop_guided: float, n_customers: int, est_avg_route_len: float):
        self.spec = spec
        self.stop_guided = stop_guided
        self.mode = spec.get("mode", "adaptive")  # 'classic_compiled' | 'adaptive' | 'always'
        self.pulse = bool(spec.get("pulse", False))
        self.w_ruin = np.asarray(spec.get("ruin_weights", DEFAULT_RUIN_WEIGHTS), dtype=np.float64)
        self.w_rec_math = np.asarray(spec.get("recreate_weights", MATH_RECREATE_WEIGHTS), dtype=np.float64)
        self.w_rec_classic = np.asarray(CLASSIC_RECREATE_WEIGHTS, dtype=np.float64)
        self.early_rounds = int(spec.get("early_rounds", 6))
        self.stag_period = int(spec.get("stag_period", 20))
        self.stag_burst = int(spec.get("stag_burst", 4))
        self.start_value = None
        self.started = self.guided = self.repaired = self.actions = self.improvements = 0
        self.restart = False
        self.generated = False
        self.full = False

        # Long-route adaptation: when n >= 800 and average route length >= 22,
        # compact neighborhood degree prevents cross-route O(L^2) stagnation while preserving close links.
        long_route_deg = int(spec.get("long_route_degree", 16))
        if bool(spec.get("long_route_adapt", True)) and n_customers >= 800 and est_avg_route_len >= 22.0:
            self.degree = long_route_deg
        else:
            self.degree = int(spec.get("degree", 0))

    def initial(self, value):
        self.start_value = float(value)

    def update(self, iteration, value, best):
        self.improvements += 1

    def _ruin_hook(self, *cols):
        out = np.zeros_like(cols[0])
        for idx, c in enumerate(cols):
            w = self.w_ruin[idx]
            if w != 0.0:
                out = out + w * c
        return out

    def _neutral_hook(self, *cols):
        return np.zeros_like(cols[0])

    def choose(self, i, features, best, gap):
        self.restart = (i < self.early_rounds) or (gap >= self.stag_period and (gap % self.stag_period) < self.stag_burst)
        if self.mode == "always":
            self.generated = clock() <= self.stop_guided
        elif self.mode == "adaptive":
            self.generated = self.restart and (clock() <= self.stop_guided)
        else:
            self.generated = False
        # Periodically use full k=32 neighborhood on fresh restarts / improvements when degree was compacted
        self.full = bool(self.degree > 0 and (gap >= 12 and (gap % 12) == 0))
        self.started += 1
        self.guided += int(self.generated)
        return {cv._RUIN.name: self._ruin_hook if self.generated else self._neutral_hook}

    def span(self, n, lo, hi, i, gap):
        if not self.pulse or self.restart:
            return lo, hi
        upper = min(hi, max(4, round(n ** 0.5)))
        return max(1, min(upper, max(3, upper // 3))), upper

    def compiled(self, routes, removed, dirty, d, weights, radii, penalty):
        w_vec = self.w_rec_math if self.generated else self.w_rec_classic
        _, actions = fast_recreate_weighted(routes, removed, dirty, d, weights, radii, penalty, w_vec)
        self.repaired += int(self.generated)
        self.actions += int(actions)


def solve_cvrp_v2(
    dmat: np.ndarray,
    demands: np.ndarray,
    capacity: float,
    *,
    spec: dict[str, Any] | None = None,
    seed: int = 141,
    time_budget_ms: float | None = None,
    max_iterations: int = 1000,
) -> tuple[list[list[int]], dict[str, Any]]:
    """Run compiled math-guided CVRP v2 solver with optional conditional terminal polish."""
    t0 = clock()
    cfg = dict(spec or {})
    w = np.asarray(demands, dtype=np.float64)
    n = len(w) - 1
    est_routes = max(1.0, float(np.sum(w)) / max(1e-9, float(capacity)))
    est_avg_len = n / est_routes

    seconds = None if time_budget_ms is None else max(0.0, float(time_budget_ms) / 1000.0)
    use_finish = bool(cfg.get("use_finish", True))
    finish_policy = cfg.get("finish") if "finish" in cfg else (_load_default_finish_policy() if use_finish else None)
    main_frac = 0.92 if (finish_policy and n <= 210) else 0.94
    stop_guided = float("inf") if seconds is None else (t0 + 0.85 * seconds)
    main_budget_ms = None if seconds is None else max(0.0, (t0 + main_frac * seconds - clock()) * 1000.0)

    ctl = _CvrpV2Controller(cfg, stop_guided, n, est_avg_len)
    paths, stats = cv.run_sisr_v2(
        dmat, w, float(capacity),
        program={"_policy": ctl},
        seed=int(seed),
        max_iterations=int(max_iterations),
        time_budget_ms=main_budget_ms,
    )
    main_s = clock() - t0
    plan_for_finish = {
        "finish": finish_policy,
        "projection": bool(cfg.get("projection", False)),
    }
    term_deadline = float("inf") if seconds is None else (t0 + 0.99 * seconds)
    paths, terminal = _finish(paths, dmat, w, float(capacity), plan_for_finish, term_deadline)
    info = {
        "iterations_completed": int(stats["iterations_completed"]),
        "main_seconds": float(main_s),
        "initial": ctl.start_value,
        "improvements": int(ctl.improvements),
        "active": int(ctl.guided),
        "calls": int(ctl.started),
        "degree": int(ctl.degree),
        "est_avg_route_len": float(est_avg_len),
        "scoring": {
            "started": int(ctl.started),
            "guided": int(ctl.guided),
            "guided_repairs": int(ctl.repaired),
            "repair_actions": int(ctl.actions),
        },
        "terminal": terminal,
    }
    return paths, info


def warm_cvrp_v2(spec: dict[str, Any] | None = None, seed: int = 141, warm_finish: bool = True) -> None:
    rng = np.random.default_rng(732)
    xy = rng.integers(0, 10001, (41, 2)).tolist()
    d = matrix(xy)
    w = np.array([0] + [5] * 40, dtype=float)
    cfg = dict(spec or {})
    cfg_nofin = dict(cfg, use_finish=False, finish=None)
    # Never expire during warmup so every Numba kernel compiles before timed cases begin.
    paths, info = solve_cvrp_v2(d, w, 50.0, spec=cfg_nofin, seed=seed, time_budget_ms=None, max_iterations=2)
    assert info["iterations_completed"] >= 2
    if warm_finish and bool(cfg.get("use_finish", True)):
        ops = "T48LRG" if bool(cfg.get("projection", False)) else "T48LR"
        for op in ops:
            _action(paths, d, w, 50.0, op, float("inf"))
