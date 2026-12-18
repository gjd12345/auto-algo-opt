"""Math-guided bilevel TSP v2 solver supporting GLS and incremental-DLB ILS."""
from __future__ import annotations

from time import perf_counter
from typing import Any, Callable

import numpy as np

from agent_skill_loop.interface_design import _tsp_v2_kernels as v2k
from agent_skill_loop.interface_design import tsp_v2 as tsp_iface
from agent_skill_loop.interface_design.runtime import compile_hook_function
from agent_skill_loop.interface_design.tsp_quality import _distance_matrix, _normalization_scale, _score_edges

from . import tsp_kernels as tk
from .tsp_space import TspV2Config, default_math_ils_config

_K_ALPHA = 14
_K_GEO_WITH_ALPHA = 4
_K_GEO_ONLY = 16


def compile_tsp_v2_hook(program: str | Callable[..., Any] | None) -> Callable[..., Any]:
    if program is None:
        return tsp_iface._classic_alpha_score
    if callable(program):
        return program
    return compile_hook_function(program, hook_name=tsp_iface._HOOK_NAME, expected_args=tsp_iface.ALPHA_FEATURES)


def _compute_alpha_graph_scaled(dmat: np.ndarray, k_alpha: int = _K_ALPHA, k_geo: int = _K_GEO_WITH_ALPHA):
    """Held-Karp 1-tree alpha graph with step budget scaled for large n up to 6,000+."""
    n = len(dmat)
    if n <= 400:
        steps = 60
    elif n <= 1200:
        steps = 35
    elif n <= 3000:
        steps = 16
    else:
        steps = 10
    upper = v2k.tour_cost(dmat, v2k.nearest_tour(dmat, dmat))
    potential = v2k._best_potential(dmat, steps, upper)
    lower, parent, weight, root_threshold, _ = v2k._one_tree(dmat, potential)
    alpha = v2k._all_pair_alpha(dmat, potential, parent, weight, root_threshold)
    directed = v2k._top_neighbors(alpha, dmat, min(k_alpha, n - 1))
    geometric = v2k._top_neighbors(dmat, dmat, min(k_geo, n - 1)) if k_geo else np.empty((n, 0), np.int64)
    ranks = np.full((n, n), k_alpha + 1, np.int32)
    for u in range(n):
        for idx in range(directed.shape[1]):
            ranks[u, directed[u, idx]] = idx + 1
    neighbors = v2k._symmetric_candidates(directed, geometric)
    return v2k.AlphaGraph(potential, lower, alpha, neighbors, ranks, steps)


def _normalize_scores(scores: np.ndarray) -> np.ndarray:
    """Scale-invariant centering so positive scalar factors cannot distort cut sampling."""
    s = np.asarray(scores, dtype=np.float64)
    if not np.isfinite(s).all():
        raise ValueError("nonfinite TSP edge scores")
    low = float(np.min(s))
    high = float(np.max(s))
    # Split-sum midpoint avoids float64 overflow on extreme positive scaling.
    center = 0.5 * low + 0.5 * high
    scale = max(high - center, center - low)
    if scale <= 0.0 or not np.isfinite(scale):
        return np.zeros_like(s)
    z = (s - center) / scale
    if not np.isfinite(z).all():
        return np.zeros_like(s)
    return np.round(z, 12)


def _pick_random_cuts(n: int, m: int, rng: np.random.Generator) -> np.ndarray:
    """Pick m sorted well-separated cut positions in [1, n-1]."""
    if n < 2 * m:
        cuts = np.sort(rng.choice(np.arange(1, n), size=m, replace=False))
        return cuts.astype(np.int64)
    min_gap = max(2, min(n // (2 * m), 16))
    for _ in range(16):
        pts = np.sort(rng.choice(np.arange(1, n), size=m, replace=False))
        gaps = np.diff(pts)
        wrap_gap = (n - pts[-1]) + pts[0]
        if int(gaps.min()) >= min_gap and int(wrap_gap) >= min_gap:
            return pts.astype(np.int64)
    # Stratified fallback
    step = n // m
    base = int(rng.integers(0, step))
    pts = np.array([1 + ((base + k * step + int(rng.integers(0, max(1, step // 2)))) % (n - 1)) for k in range(m)], dtype=np.int64)
    pts = np.unique(pts)
    while len(pts) < m:
        c = int(rng.integers(1, n))
        if c not in pts:
            pts = np.sort(np.append(pts, c))
    return pts[:m]


def _pick_guided_cuts(
    scores: np.ndarray,
    n: int,
    m: int,
    rng: np.random.Generator,
    stagnation: int,
) -> np.ndarray:
    """Select m sorted cut positions biased toward high-scoring suspicious edges."""
    z = _normalize_scores(scores)
    if float(np.max(z) - np.min(z)) <= 0.0 or n < 2 * m:
        return _pick_random_cuts(n, m, rng)

    order = np.argsort(-z, kind="stable")
    # Widen exploration smoothly as stagnation grows; always clamp pool to <= n.
    pool_frac = min(0.50, 0.14 + 0.008 * min(stagnation, 45))
    top_pool = min(n, max(4 * m, int(n * pool_frac)))
    min_gap = max(2, min(n // (2 * m + 2), 14))
    power = max(1.3, 2.5 - 0.02 * min(stagnation, 50))

    chosen: list[int] = []
    # Pick at least m-1 cuts from high-score pool (last cut can add mild diversity when stagnant)
    guided_count = m if stagnation < 20 else max(2, m - 1)
    attempts = 0
    while len(chosen) < guided_count and attempts < 60:
        attempts += 1
        rank = int(top_pool * (rng.random() ** power))
        if rank >= n:
            rank = n - 1
        # Edge idx connects tour[idx] -> tour[(idx+1)%n], so interior cut position is idx + 1 in [1, n-1].
        pos = int((order[rank] + 1) % n)
        if pos == 0:
            # Wrap-around edge (n-1 -> 0) cannot be an interior cut in [1, n-1]; skip cleanly.
            continue
        if all(min((pos - c) % n, (c - pos) % n) >= min_gap for c in chosen):
            chosen.append(pos)

    # Fill any remaining cuts cleanly from stratified / random valid positions
    fill_attempts = 0
    while len(chosen) < m and fill_attempts < 80:
        fill_attempts += 1
        pos = int(rng.integers(1, n))
        if all(min((pos - c) % n, (c - pos) % n) >= max(2, min_gap // 2) for c in chosen):
            chosen.append(pos)
    while len(chosen) < m:
        pos = int(rng.integers(1, n))
        if pos not in chosen:
            chosen.append(pos)
    return np.sort(np.asarray(chosen, dtype=np.int64))


def solve_tsp_v2(
    dmat: np.ndarray,
    *,
    config: TspV2Config | dict | None = None,
    program: str | Callable[..., Any] | None = None,
    seed: int = 141,
    time_budget_ms: float | None = None,
    max_iterations: int = 100000,
) -> tuple[list[int], dict[str, Any]]:
    """Solve symmetric TSP with extended bilevel v2 macro-paradigm & math-guided hooks."""
    t0 = perf_counter()
    cfg = default_math_ils_config() if config is None else (
        config if isinstance(config, TspV2Config) else TspV2Config.from_dict(config)
    )
    slots = cfg.slots
    matrix = _distance_matrix(dmat)
    n = len(matrix)
    if n <= 3:
        return list(range(n)), {"best_cost": float(tk.tour_cost(matrix, np.arange(n, dtype=np.int64))), "iterations_completed": 0}

    budget_s = None if time_budget_ms is None else max(0.0, float(time_budget_ms) / 1000.0)
    # Reserve small safety margin for serialization & return
    margin_s = 0.0 if budget_s is None else min(0.18, max(0.03, 0.04 * budget_s))
    deadline = None if budget_s is None else (t0 + max(0.0, budget_s - margin_s))

    def expired() -> bool:
        return deadline is not None and perf_counter() >= deadline

    scale = float(matrix.max())
    tol = scale * 1e-12
    hook = compile_tsp_v2_hook(program)
    rng = np.random.default_rng(int(seed))

    if budget_s is not None and budget_s <= 0.0:
        fast_tour = tk.nn_tour_from(matrix, 0)
        fc = float(tk.tour_cost(matrix, fast_tour))
        return fast_tour.tolist(), {
            "best_cost": fc, "init_cost": fc, "first_ls_cost": fc,
            "iterations_completed": 0, "kicks": 0, "ls_moves": 0,
            "improvements": 0, "three_opt_triggers": 0,
            "hook_call_count": 0, "informative_hook_calls": 0,
            "alpha_time_s": 0.0, "init_time_s": float(perf_counter() - t0),
            "search_time_s": 0.0, "config_id": cfg.config_id,
        }

    # 1. Candidate graph construction
    t_alpha0 = perf_counter()
    graph = None
    if slots["candidate_graph"] == "alpha_1tree":
        graph = _compute_alpha_graph_scaled(matrix, _K_ALPHA, _K_GEO_WITH_ALPHA)
        neighbors = graph.neighbors
        sigma = _normalization_scale(matrix, graph.lower_bound)
        k_rank_denom = float(_K_ALPHA + 1)
    else:
        neighbors = tk.build_geometric_knn_fast(matrix, _K_GEO_ONLY)
        sigma = 1.0
        k_rank_denom = float(_K_GEO_ONLY + 1)
    alpha_time_s = perf_counter() - t_alpha0

    ls_mode = slots["local_search"]
    use_or_opt = True
    always_three_opt = ls_mode == "two_three_or_opt"
    adaptive_three_opt = ls_mode == "adaptive_depth"
    k3_lim = 12 if n <= 2500 else 8

    def full_descend(tour: np.ndarray, *, three_opt: bool = False) -> tuple[np.ndarray, int]:
        t = tour.copy()
        active = np.ones(n, dtype=np.bool_)
        mv = tk.local_search_dlb(matrix, t, neighbors, active, tol, use_or_opt, three_opt, 40, k3_lim)
        return t, int(mv)

    # 2. Initialization (single_start vs multi_start_diverse)
    t_init0 = perf_counter()
    elites: list[tuple[float, np.ndarray]] = []
    ls_moves_total = 0
    three_opt_triggers = 0

    def register_start(raw_tour: np.ndarray, do_3opt: bool) -> tuple[np.ndarray, float]:
        nonlocal ls_moves_total, three_opt_triggers
        t_opt, mv = full_descend(raw_tour, three_opt=do_3opt)
        ls_moves_total += mv
        if do_3opt:
            three_opt_triggers += 1
        c = float(tk.tour_cost(matrix, t_opt))
        return t_opt, c

    if slots["init"] == "single_start":
        t_geo = tk.nn_tour_from(matrix, 0)
        if graph is not None:
            t_alp = v2k.nearest_tour(matrix, graph.alpha)
            raw_init = t_alp if tk.tour_cost(matrix, t_alp) < tk.tour_cost(matrix, t_geo) else t_geo
        else:
            raw_init = t_geo
        init_cost = float(tk.tour_cost(matrix, raw_init))
        best, best_cost = register_start(raw_init, always_three_opt or adaptive_three_opt)
        first_ls_cost = best_cost
        elites.append((best_cost, best.copy()))
    else:
        # Multi-start diverse: alpha-greedy, distance-greedy, plus evenly-spaced NN starts
        candidates_raw: list[np.ndarray] = []
        if graph is not None:
            candidates_raw.append(tk.greedy_edge_tour(matrix, neighbors, graph.alpha, True))
        candidates_raw.append(tk.greedy_edge_tour(matrix, neighbors, matrix, False))
        max_nn = 8 if n <= 1200 else (4 if n <= 3000 else 2)
        init_deadline = None if deadline is None else min(deadline, t_init0 + 0.22 * max(0.05, deadline - t_init0))
        starts = [int((k * n) // max_nn) for k in range(max_nn)]
        for s_idx in starts:
            if init_deadline is not None and perf_counter() >= init_deadline and len(candidates_raw) >= 2:
                break
            candidates_raw.append(tk.nn_tour_from(matrix, s_idx))

        init_cost = float(min(tk.tour_cost(matrix, t) for t in candidates_raw))
        best = None
        best_cost = float("inf")
        for idx_s, raw_t in enumerate(candidates_raw):
            if idx_s > 0 and init_deadline is not None and perf_counter() >= init_deadline:
                break
            t_opt, c = register_start(raw_t, always_three_opt)
            if c < best_cost - tol:
                best, best_cost = t_opt, c
            # Maintain diverse elite pool (up to 3 basins separated by edge distance >= 0.04)
            is_distinct = all(tk.tour_edge_distance(t_opt, et) >= 0.04 for _, et in elites)
            if is_distinct:
                elites.append((c, t_opt.copy()))
                elites.sort(key=lambda pair: pair[0])
                if len(elites) > 3:
                    elites.pop()
            elif elites and c < elites[0][0] - tol:
                elites[0] = (c, t_opt.copy())
        assert best is not None
        if adaptive_three_opt and not expired():
            best, mv3 = full_descend(best, three_opt=True)
            ls_moves_total += mv3
            three_opt_triggers += 1
            best_cost = float(tk.tour_cost(matrix, best))
        first_ls_cost = best_cost

    init_time_s = perf_counter() - t_init0
    if graph is None:
        sigma = best_cost / n or scale or 1.0

    # Pre-allocated arrays for 8-feature hook
    zero_n = np.zeros(n, dtype=np.float64)
    one_n = np.ones(n, dtype=np.float64)
    penalties = np.zeros((n, n), dtype=np.int32)
    t_search0 = perf_counter()
    improvements = 0
    kicks = 0
    hook_calls = 0
    informative = 0
    iterations_done = 0

    def compute_features(tour_arr: np.ndarray, stag: int, prog: float, stag_denom: float):
        right = np.roll(tour_arr, -1)
        counts = penalties[tour_arr, right]
        if graph is None:
            a_norm, r_u, r_v, dgap = zero_n, one_n, one_n, zero_n
        else:
            a_norm = graph.alpha[tour_arr, right] / sigma
            r_u = graph.ranks[tour_arr, right] / k_rank_denom
            r_v = graph.ranks[right, tour_arr] / k_rank_denom
            dgap = np.full(n, max(0.0, best_cost - graph.lower_bound) / sigma)
        return right, (
            matrix[tour_arr, right] / sigma,
            a_norm,
            r_u,
            r_v,
            dgap,
            counts / (1.0 + counts),
            np.full(n, prog),
            np.full(n, min(stag / stag_denom, 1.0)),
        )

    # 3A. GLS paradigm
    if slots["paradigm"] == "gls":
        plain_pen = np.zeros((1, 1), dtype=np.int32)
        present = v2k.candidate_mask(neighbors) if (always_three_opt or adaptive_three_opt) else None
        current = best.copy()
        stagnation = 0
        for it in range(max_iterations):
            if expired():
                break
            prog = (perf_counter() - t_search0) / max(1e-6, deadline - t_search0) if deadline is not None else (it / max(1, max_iterations - 1))
            prog = min(1.0, max(0.0, prog))
            right, feats = compute_features(current, stagnation, prog, float(tsp_iface._STAGNATION_LIMIT))
            scores = _score_edges(hook, feats)
            hook_calls += 1
            if bool(np.any(scores != scores[0])):
                informative += 1
            m_idx = int(np.argmax(scores))
            u, v = int(current[m_idx]), int(right[m_idx])
            penalties[u, v] += 1
            penalties[v, u] += 1

            current = v2k.local_search(
                current, matrix, neighbors, penalties, tsp_iface._GLS_WEIGHT * sigma, tol,
                present=None, use_or_opt=use_or_opt, use_three_opt=False,
            )
            polished, mv = full_descend(current, three_opt=always_three_opt)
            ls_moves_total += mv
            cost = float(tk.tour_cost(matrix, polished))
            if adaptive_three_opt and cost < best_cost * 1.003 and not expired():
                polished, mv3 = full_descend(polished, three_opt=True)
                ls_moves_total += mv3
                three_opt_triggers += 1
                cost = float(tk.tour_cost(matrix, polished))
            iterations_done += 1
            if cost < best_cost - tol:
                best, best_cost = polished, cost
                current = polished
                stagnation = 0
                improvements += 1
            else:
                stagnation += 1
                if n >= 8 and stagnation % tsp_iface._STAGNATION_LIMIT == 0:
                    cuts = _pick_random_cuts(n, 4, rng)
                    kicked, touched = tk.kick_double_bridge(best, int(cuts[0]), int(cuts[1]), int(cuts[2]), int(cuts[3]))
                    active = np.zeros(n, dtype=np.bool_)
                    active[touched] = True
                    mv = tk.local_search_dlb(matrix, kicked, neighbors, active, tol, use_or_opt, always_three_opt, 40, k3_lim)
                    ls_moves_total += mv
                    penalties //= 2
                    kicks += 1
                    current = kicked
                    kc = float(tk.tour_cost(matrix, current))
                    if kc < best_cost - tol:
                        best, best_cost = current.copy(), kc
                        stagnation = 0
                        improvements += 1
    else:
        # 3B. High-frequency Incremental-DLB ILS (standard_kick vs math-guided guided_kick)
        guided = slots["perturbation"] == "guided_kick"
        stagnation = 0
        # Cached edge-level arrays for current best tour (refreshed only when best updates)
        cached_best_id = -1
        best_right = None
        best_edge_len = None
        best_alpha = None
        best_ru = None
        best_rv = None
        best_dgap = None

        def refresh_best_cache():
            nonlocal cached_best_id, best_right, best_edge_len, best_alpha, best_ru, best_rv, best_dgap
            best_right = np.roll(best, -1)
            best_edge_len = matrix[best, best_right] / sigma
            if graph is None:
                best_alpha, best_ru, best_rv, best_dgap = zero_n, one_n, one_n, zero_n
            else:
                best_alpha = graph.alpha[best, best_right] / sigma
                best_ru = graph.ranks[best, best_right] / k_rank_denom
                best_rv = graph.ranks[best_right, best] / k_rank_denom
                best_dgap = np.full(n, max(0.0, best_cost - graph.lower_bound) / sigma)
            cached_best_id = improvements

        refresh_best_cache()
        active_buf = np.zeros(n, dtype=np.bool_)
        # Maintain a working base tour (usually best; occasionally explores diverse elite on deep stagnation)
        base_tour = best
        base_is_best = True

        for it in range(max_iterations):
            if expired():
                break

            # Occasionally probe a diverse elite basin under deep stagnation
            if len(elites) > 1 and stagnation > 0 and stagnation % 40 == 0:
                base_tour = elites[(stagnation // 40) % len(elites)][1]
                base_is_best = False
            else:
                base_tour = best
                base_is_best = True

            # Determine kick intensity: 1..4 chained kicks (periodic + mild stagnation boost)
            # Mix 4-cut double-bridge (strong non-sequential) and 3-cut segment-swap
            n_kicks = 1 + (it % 4)
            if stagnation >= 30:
                n_kicks = min(5, n_kicks + 1)

            cand = base_tour
            active_buf[:] = False

            if guided:
                if base_is_best and cached_best_id != improvements:
                    refresh_best_cache()
                prog = (perf_counter() - t_search0) / max(1e-6, deadline - t_search0) if deadline is not None else (it / max(1, max_iterations - 1))
                prog = min(1.0, max(0.0, prog))
                if base_is_best:
                    counts = penalties[best, best_right]
                    feats = (
                        best_edge_len, best_alpha, best_ru, best_rv, best_dgap,
                        counts / (1.0 + counts),
                        np.full(n, prog),
                        np.full(n, min(stagnation / 32.0, 1.0)),
                    )
                    right_ref = best_right
                else:
                    right_ref, feats = compute_features(cand, stagnation, prog, 32.0)
                scores = _score_edges(hook, feats)
                hook_calls += 1
                if bool(np.any(scores != scores[0])):
                    informative += 1

                # First kick uses math-guided cuts on the evaluated tour
                use_db = ((it % 3) != 0) and (n >= 8)
                m_cuts = 4 if use_db else 3
                cuts = _pick_guided_cuts(scores, n, m_cuts, rng, stagnation)
                # Record kicked edges in penalty matrix so hook avoids over-cutting same edges
                for cp in cuts:
                    e_idx = int((cp - 1) % n)
                    u, v = int(cand[e_idx]), int(right_ref[e_idx])
                    penalties[u, v] += 1
                    penalties[v, u] += 1
                if use_db:
                    cand, touched = tk.kick_double_bridge(cand, int(cuts[0]), int(cuts[1]), int(cuts[2]), int(cuts[3]))
                else:
                    cand, touched = tk.kick_segment_swap(cand, int(cuts[0]), int(cuts[1]), int(cuts[2]))
                active_buf[touched] = True
                # Subsequent chained kicks (when n_kicks > 1) expand escape radius rapidly
                for k_step in range(1, n_kicks):
                    use_db2 = (((it + k_step) % 2) == 0) and (n >= 8)
                    c2 = _pick_random_cuts(n, 4 if use_db2 else 3, rng)
                    if use_db2:
                        cand, t2 = tk.kick_double_bridge(cand, int(c2[0]), int(c2[1]), int(c2[2]), int(c2[3]))
                    else:
                        cand, t2 = tk.kick_segment_swap(cand, int(c2[0]), int(c2[1]), int(c2[2]))
                    active_buf[t2] = True
            else:
                # Standard unguided ILS kick
                for k_step in range(n_kicks):
                    use_db = (((it + k_step) % 3) != 0) and (n >= 8)
                    cuts = _pick_random_cuts(n, 4 if use_db else 3, rng)
                    if use_db:
                        cand, touched = tk.kick_double_bridge(cand, int(cuts[0]), int(cuts[1]), int(cuts[2]), int(cuts[3]))
                    else:
                        cand, touched = tk.kick_segment_swap(cand, int(cuts[0]), int(cuts[1]), int(cuts[2]))
                    active_buf[touched] = True

            kicks += n_kicks
            # Incremental DLB descent starting ONLY from touched endpoints!
            mv = tk.local_search_dlb(matrix, cand, neighbors, active_buf, tol, use_or_opt, always_three_opt, 40, k3_lim)
            ls_moves_total += mv
            cost = float(tk.tour_cost(matrix, cand))

            # Adaptive depth: trigger candidate 3-opt polish when candidate is near-incumbent or improves best
            if adaptive_three_opt and cost < best_cost * 1.0035 and not expired():
                active_buf[:] = True
                mv3 = tk.local_search_dlb(matrix, cand, neighbors, active_buf, tol, use_or_opt, True, 20, k3_lim)
                ls_moves_total += mv3
                three_opt_triggers += 1
                cost = float(tk.tour_cost(matrix, cand))

            iterations_done += 1
            if cost < best_cost - tol:
                # Re-activate all cities for a bounded DLB verification pass on the new incumbent.
                if not expired():
                    active_buf[:] = True
                    mv_v = tk.local_search_dlb(matrix, cand, neighbors, active_buf, tol, use_or_opt, always_three_opt or adaptive_three_opt, 20, k3_lim)
                    ls_moves_total += mv_v
                    cost = float(tk.tour_cost(matrix, cand))
                best = cand.copy()
                best_cost = cost
                stagnation = 0
                improvements += 1
                penalties //= 2
            else:
                stagnation += 1
                if guided and stagnation % 32 == 0:
                    penalties //= 2

    search_time_s = perf_counter() - t_search0
    info = {
        "best_cost": float(best_cost),
        "init_cost": float(init_cost),
        "first_ls_cost": float(first_ls_cost),
        "iterations_completed": int(iterations_done),
        "kicks": int(kicks),
        "ls_moves": int(ls_moves_total),
        "improvements": int(improvements),
        "three_opt_triggers": int(three_opt_triggers),
        "hook_call_count": int(hook_calls),
        "informative_hook_calls": int(informative),
        "alpha_time_s": float(alpha_time_s),
        "init_time_s": float(init_time_s),
        "search_time_s": float(search_time_s),
        "config_id": cfg.config_id,
    }
    return best.tolist(), info
