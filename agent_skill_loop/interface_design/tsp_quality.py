"""Iteration-budgeted guided local search and iterated local search for TSP."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

import numpy as np

from . import _tsp_quality_kernels as kernels
from .contracts import HookSpec
from .templates import TemplateSpec, compute_template_source_sha256, register_template
from .tsp_adapter import TSP_PROTOCOL_ID, _immutable_array

TSP_QUALITY_TEMPLATE_KEY = ("tsp_gls_ils_dual", "v1")

_EDGE_SCORE = HookSpec(
    "score_penalize_edges",
    ("edge_len_norm", "delta_norm", "rank_u_norm", "rank_v_norm", "penalty_norm", "iter_frac", "stag_ratio"),
    "edge_len_norm",
)
_HOOK_HEADER = f"def {_EDGE_SCORE.name}({', '.join(_EDGE_SCORE.signature)}):\n"
CLASSIC_TSP_GLS_PROGRAM = _HOOK_HEADER + "    return edge_len_norm / (1.0 + penalty_norm)\n"
THEOREM_B_TSP_GLS_PROGRAM = _HOOK_HEADER + "    return (edge_len_norm + 1.5 * delta_norm) * (1.0 - penalty_norm)\n"

_STAGNATION_LIMIT = 8
_GLS_WEIGHT = 0.15


def classic_tsp_gls(edge_len_norm, delta_norm, rank_u_norm, rank_v_norm, penalty_norm, iter_frac, stag_ratio):
    return edge_len_norm / (1.0 + penalty_norm)


def theorem_b_tsp_gls(edge_len_norm, delta_norm, rank_u_norm, rank_v_norm, penalty_norm, iter_frac, stag_ratio):
    return (edge_len_norm + 1.5 * delta_norm) * (1.0 - penalty_norm)


def _distance_matrix(dmat: np.ndarray) -> np.ndarray:
    matrix = np.ascontiguousarray(dmat, dtype=np.float64)
    n = len(matrix) if matrix.ndim == 2 else 0
    if n < 3 or matrix.shape != (n, n):
        raise ValueError("expected a square TSP distance matrix with at least three cities")
    if (not np.isfinite(matrix).all() or np.any(matrix < 0)
            or np.any(matrix.diagonal() != 0) or not np.array_equal(matrix, matrix.T)):
        raise ValueError("expected finite, nonnegative symmetric distances with a zero diagonal")
    return matrix


def _tour_cost(dmat: np.ndarray, tour: np.ndarray) -> float:
    total = 0.0
    for i, city in enumerate(tour):
        total += float(dmat[city, tour[(i + 1) % len(tour)]])
    return total


def _normalization_scale(dmat: np.ndarray, lower_bound: float) -> float:
    sigma = lower_bound / len(dmat)
    if sigma > 0.0:
        return sigma
    # Rounded distances can admit zero-cost 1-trees. Keep the same units for
    # such instances, including those whose tours still have positive cost.
    return float(dmat.max()) or 1.0


def _diagnostics(lower_bound: float, cost: float, excess: np.ndarray, sigma: float) -> dict[str, float | None]:
    total_excess = float(excess.sum())
    gap = 100.0 * (cost - lower_bound) / lower_bound if lower_bound > 0.0 else (None if cost else 0.0)
    return {
        "L_1T": lower_bound,
        "gap_above_1T_pct": max(0.0, gap) if gap is not None else None,
        "sum_delta_e_norm": total_excess / sigma,
        "fraction_nonzero_delta_edges": float(np.count_nonzero(excess > 1e-12 * sigma) / len(excess)),
        "top_excess_edge_ratio": float(excess.max() / total_excess) if total_excess > 0.0 else 0.0,
    }


def compute_theorem_b_diagnostics(
    dmat: np.ndarray, best_tour: Sequence[int] | np.ndarray, *, use_numba: bool = True,
) -> dict[str, float | None]:
    """Return the 1-tree bound, tour gap, and distribution of forced-edge excess.

    The top-excess ratio is the share of total excess on the highest-excess edge.
    A zero-cost bound on a positive-cost tour has an undefined percentage gap.
    """
    matrix = _distance_matrix(dmat)
    tour = np.asarray(best_tour)
    n = len(matrix)
    if tour.dtype.kind not in "iu" or tour.shape != (n,) or not np.array_equal(np.sort(tour), np.arange(n)):
        raise ValueError("expected a Hamiltonian tour in 0-based city indices")
    dual = kernels.compute_held_karp_1tree(matrix, use_numba=use_numba)
    edges = np.column_stack((tour, np.roll(tour, -1)))
    excess = dual.edge_excesses(matrix, edges, use_numba=use_numba)
    return _diagnostics(dual.lower_bound, _tour_cost(matrix, tour), excess,
                        _normalization_scale(matrix, dual.lower_bound))


def _cache_excess(
    matrix: np.ndarray, dual: kernels.OneTreeDual, cache: np.ndarray,
    left: np.ndarray, right: np.ndarray, use_numba: bool,
) -> np.ndarray:
    missing = np.isnan(cache[left, right])
    if missing.any():
        a, b = left[missing], right[missing]
        values = dual.edge_excesses(matrix, np.column_stack((a, b)), use_numba=use_numba)
        cache[a, b] = cache[b, a] = values
    return cache[left, right]


def _score_edges(hook: Callable[..., Any], features: tuple[np.ndarray, ...]) -> np.ndarray:
    try:
        scores = np.asarray(hook(*map(_immutable_array, features)))
    except ValueError as exc:
        if "read-only" in str(exc) or "WRITEABLE flag" in str(exc):
            raise ValueError("candidate_mutated_input:TSP hook inputs are immutable") from exc
        raise
    if scores.shape != features[0].shape or scores.dtype.kind not in "iuf":
        raise ValueError("invalid_return:expected one real score per tour edge")
    scores = scores.astype(np.float64, copy=False)
    if not np.isfinite(scores).all():
        raise ValueError("nonfinite_hook_scores:expected finite tour-edge scores")
    return scores


def _edge_priority(scores: np.ndarray) -> np.ndarray:
    priority = np.argsort(-scores, kind="stable")
    magnitude = float(np.max(np.abs(scores)))
    if magnitude == 0.0:
        return priority
    # Geometrically tied edges can differ by a few ulps after scaling. Retain
    # tour order within score groups that are equal to numerical precision.
    ordered = scores[priority] / magnitude
    adjacent_scale = np.maximum(np.abs(ordered[:-1]), np.abs(ordered[1:]))
    ties = np.flatnonzero(ordered[:-1] - ordered[1:] <= 1e-12 * adjacent_scale)
    if not len(ties):
        return priority
    breaks = np.diff(ties) > 1
    starts = ties[np.r_[True, breaks]]
    stops = ties[np.r_[breaks, True]] + 2
    for start, stop in zip(starts, stops):
        priority[start:stop] = np.sort(priority[start:stop])
    return priority


def _guided_cuts(priority: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    n = len(priority)
    # Preserve the highest-scoring compatible cuts and use the seed to vary
    # the last cut among the leading candidates with nonempty intervening paths.
    blocked = np.zeros(n, dtype=bool)
    cuts = []
    for _ in range(3):
        choices = priority[~blocked[priority]]
        if not len(choices):
            break
        cut = int(choices[0])
        cuts.append(cut)
        blocked[[(cut - 1) % n, cut, (cut + 1) % n]] = True
    choices = priority[~blocked[priority]][:3]
    if len(cuts) == 3 and len(choices):
        return np.asarray([*cuts, int(rng.choice(choices))], dtype=np.int64)
    return (priority[0] + np.arange(0, 8, 2, dtype=np.int64)) % n


def run_tsp_gls_ils_dual_v1(
    dmat: np.ndarray, hook: Callable[..., Any] | None = None, *, postprocess_mode: str = "none",
    time_budget_ms: float | None = None, template_options: Mapping[str, Any] | None = None,
    capture_merge_sequence: bool = False,
) -> tuple[list[int], dict[str, Any]]:
    """Improve a farthest-insertion tour under a fixed iteration budget."""
    if postprocess_mode != "none":
        raise ValueError("unsupported_postprocess_mode")
    options = template_options or {}
    iterations = int(options.get("max_iterations", 100))
    k = int(options.get("k_nn", 24))
    seed = int(options.get("seed", 0))
    use_numba = bool(options.get("use_numba", True))
    if iterations < 0 or k < 1 or seed < 0:
        raise ValueError("expected nonnegative max_iterations and seed and positive k_nn")

    matrix = _distance_matrix(dmat)
    n = len(matrix)
    rng = np.random.default_rng(seed)
    score = classic_tsp_gls if hook is None else hook
    knn, ranks = kernels.build_knn_table(matrix, k=k, use_numba=use_numba)
    dual = kernels.compute_held_karp_1tree(matrix, use_numba=use_numba)
    sigma = _normalization_scale(matrix, dual.lower_bound)
    excess = np.full(matrix.shape, np.nan, dtype=np.float64)
    rows, columns = np.nonzero(knn >= 0)
    neighbors = knn[rows, columns]
    undirected = rows < neighbors
    _cache_excess(matrix, dual, excess, rows[undirected], neighbors[undirected], use_numba)

    initial = kernels.farthest_insertion(matrix, use_numba=use_numba)
    current = best = kernels.knn_local_search(initial, matrix, knn, use_numba=use_numba)
    best_cost = _tour_cost(matrix, best)
    cost_tolerance = float(matrix.max()) * n * 1e-12
    penalties = np.zeros(matrix.shape, dtype=np.int64)
    stagnation = informative = kicks = 0
    actions: list[list[int]] = []

    for iteration in range(iterations):
        left, right = current, np.roll(current, -1)
        edge_excess = _cache_excess(matrix, dual, excess, left, right, use_numba)
        counts = penalties[left, right]
        features = (
            matrix[left, right] / sigma, edge_excess / sigma,
            ranks[left, right] / (k + 1), ranks[right, left] / (k + 1), counts / (1.0 + counts),
            np.full(n, iteration / max(1, iterations - 1), dtype=np.float64),
            np.full(n, min(stagnation / _STAGNATION_LIMIT, 1.0), dtype=np.float64),
        )
        scores = _score_edges(score, features)
        informative += int(np.any(scores != scores[0]))
        priority = _edge_priority(scores)
        top = priority[:2]
        a, b = left[top], right[top]
        penalties[a, b] += 1
        penalties[b, a] += 1
        if capture_merge_sequence:
            actions.extend([int(u), int(v)] for u, v in zip(a, b))

        current = kernels.knn_local_search(left, matrix, knn, penalties, _GLS_WEIGHT * sigma, use_numba=use_numba)
        # Continue GLS from its augmented local optimum. True-cost polishing
        # supplies the incumbent without undoing movements through penalized space.
        polished = kernels.knn_local_search(current, matrix, knn, use_numba=use_numba)
        cost = _tour_cost(matrix, polished)
        if cost < best_cost - cost_tolerance:
            best, best_cost = polished, cost
            stagnation = 0
            continue

        stagnation += 1
        if n >= 8 and stagnation % _STAGNATION_LIMIT == 0:
            cuts = _guided_cuts(priority, rng)
            kicked = kernels.double_bridge_kick(left, cuts, use_numba=use_numba)
            current = kernels.knn_local_search(kicked, matrix, knn, use_numba=use_numba)
            kicks += 1
            penalties //= 2
            cost = _tour_cost(matrix, current)
            if cost < best_cost - cost_tolerance:
                best, best_cost = current, cost
                stagnation = 0

    best_excess = _cache_excess(matrix, dual, excess, best, np.roll(best, -1), use_numba)
    meta = {
        "best_cost": best_cost,
        "iterations": iterations,
        "iterations_completed": iterations,
        "hook_call_count": iterations,
        "informative_hook_calls": informative,
        "kicks": kicks,
        "budget_exhausted": False,
        "stop_reason": "iteration_budget",
        "diagnostics": _diagnostics(dual.lower_bound, best_cost, best_excess, sigma),
    }
    if capture_merge_sequence:
        meta.update(first_action=actions[0] if actions else None, construction_actions=actions,
                    pre_postprocess_tour=initial.tolist())
    return best.tolist(), meta


register_template(TemplateSpec(
    template_id=TSP_QUALITY_TEMPLATE_KEY[0],
    template_version=TSP_QUALITY_TEMPLATE_KEY[1],
    problem_family="tsp",
    paradigm="guided_local_search",
    hook_name=_EDGE_SCORE.name,
    hook_signature=_EDGE_SCORE.signature,
    allowed_postprocess_modes=frozenset({"none"}),
    runner=run_tsp_gls_ils_dual_v1,
    default_task_description=(
        "Score each edge of the current closed tour for penalization and guided perturbation. "
        "All seven inputs are read-only, dimensionless float64 vectors with one entry per edge. "
        "Edge length and exact forced-inclusion 1-tree excess use the same instance scale. "
        "Endpoint ranks are directed, and smaller ranks describe closer neighbors. "
        "Penalty, iteration progress, and stagnation are normalized to [0, 1]. "
        "Return one finite score per edge. Larger scores take priority."
    ),
    default_template_program=CLASSIC_TSP_GLS_PROGRAM,
    default_baseline_hook_code=CLASSIC_TSP_GLS_PROGRAM,
    template_source_sha256=compute_template_source_sha256(
        run_tsp_gls_ils_dual_v1, classic_tsp_gls, _distance_matrix, _tour_cost, _normalization_scale,
        _diagnostics, _cache_excess, _score_edges, _edge_priority, _immutable_array, _guided_cuts, kernels,
    ),
    advisory_deadline_supported=False,
    protocol_id=TSP_PROTOCOL_ID,
    hook_specs=(_EDGE_SCORE,),
    baseline_hook_implementations={_EDGE_SCORE.name: CLASSIC_TSP_GLS_PROGRAM},
))
