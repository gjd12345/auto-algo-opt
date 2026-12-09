"""Versioned penalty-scoring interfaces for alpha-guided and native TSP GLS."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import numpy as np

from . import _tsp_v2_kernels as kernels
from ._tsp_quality_kernels import double_bridge_kick
from .contracts import HookSpec
from .templates import TemplateSpec, compute_template_source_sha256, register_template
from .tsp_adapter import TSP_PROTOCOL_ID, _immutable_array
from .tsp_quality import _distance_matrix, _normalization_scale, _score_edges

TSP_V2_TEMPLATE_KEY = ("tsp_v2_alpha_gls", "v1")
TSP_NATIVE_RAW_TEMPLATE_KEY = ("tsp_native_raw_gls", "v1")
_HOOK_NAME = "score_penalize_edges"
ALPHA_FEATURES = (
    "edge_len_norm", "alpha_norm", "alpha_rank_u", "alpha_rank_v",
    "dual_gap_norm", "penalty_norm", "iter_frac", "stag_ratio",
)
NATIVE_FEATURES = ("edge_len_norm", "penalty_norm")
_ALPHA_HEADER = f"def {_HOOK_NAME}({', '.join(ALPHA_FEATURES)}):\n"
_NATIVE_HEADER = f"def {_HOOK_NAME}({', '.join(NATIVE_FEATURES)}):\n"
_NATIVE_RULE = "    return edge_len_norm / (1.0 + penalty_norm)\n"
CLASSIC_TSP_V2_PROGRAM = _ALPHA_HEADER + _NATIVE_RULE
THEOREM_B2_ANALYTICAL_PROGRAM = (
    _ALPHA_HEADER
    + "    edge_priority = edge_len_norm + alpha_norm + np.maximum(alpha_norm - dual_gap_norm, 0.0)\n"
    + "    return edge_priority / (1.0 + penalty_norm)\n"
)
NATIVE_RAW_TSP_SEED = _NATIVE_HEADER + _NATIVE_RULE

_GLS_WEIGHT = 0.15
_K_ALPHA = 20
_STAGNATION_LIMIT = 8


def _classic_score(edge_len_norm, penalty_norm):
    return edge_len_norm / (1.0 + penalty_norm)


def _classic_alpha_score(edge_len_norm, alpha_norm, alpha_rank_u, alpha_rank_v,
                         dual_gap_norm, penalty_norm, iter_frac, stag_ratio):
    return _classic_score(edge_len_norm, penalty_norm)


def _budget(template_options, postprocess_mode):
    if postprocess_mode != "none":
        raise ValueError("unsupported_postprocess_mode")
    options = template_options or {}
    iterations = int(options.get("max_iterations", 100))
    seed = int(options.get("seed", 0))
    if iterations < 0 or seed < 0:
        raise ValueError("expected nonnegative max_iterations and seed")
    return iterations, seed


def _penalize(hook, features, tour, right, penalties):
    scores = _score_edges(hook, features)
    maximum = np.argmax(scores)
    u, v = int(tour[maximum]), int(right[maximum])
    penalties[u, v] += 1
    penalties[v, u] += 1
    return [u, v], bool(np.any(scores != scores[0]))


def _result(best, cost, iterations, informative, kicks, diagnostics, initial, actions):
    meta = {
        "best_cost": cost,
        "iterations": iterations,
        "iterations_completed": iterations,
        "hook_call_count": iterations,
        "informative_hook_calls": informative,
        "kicks": kicks,
        "budget_exhausted": False,
        "stop_reason": "iteration_budget",
        "diagnostics": diagnostics,
    }
    if actions is not None:
        meta.update(first_action=actions[0] if actions else None, construction_actions=actions,
                    pre_postprocess_tour=initial.tolist())
    return best.tolist(), meta


def tsp_native_raw_gls(
    dmat: np.ndarray, hook: Callable[..., Any] | None = None, *, postprocess_mode: str = "none",
    time_budget_ms: float | None = None, template_options: Mapping[str, Any] | None = None,
    capture_merge_sequence: bool = False,
) -> tuple[list[int], dict[str, Any]]:
    """Freeze geometric k=20 NN + 2-opt GLS behind a two-vector hook."""
    iterations, _ = _budget(template_options, postprocess_mode)
    matrix = _distance_matrix(dmat)
    n = len(matrix)
    scale = float(matrix.max())
    tol = scale * 1e-12
    hook = _classic_score if hook is None else hook
    neighbors = kernels.geometric_candidates(matrix)
    penalties = np.zeros(matrix.shape, dtype=np.int32)
    initial = kernels.nearest_tour(matrix, matrix)
    current = best = kernels.native_two_opt(initial, matrix, neighbors, penalties, 0.0, tol)
    best_cost = kernels.tour_cost(matrix, best)
    sigma = best_cost / n or scale or 1.0
    informative = 0
    actions = [] if capture_merge_sequence else None
    for _ in range(iterations):
        right = np.roll(current, -1)
        counts = penalties[current, right]
        features = (matrix[current, right] / sigma, counts / (1.0 + counts))
        action, signal = _penalize(hook, features, current, right, penalties)
        informative += signal
        if actions is not None:
            actions.append(action)
        current = kernels.native_two_opt(current, matrix, neighbors, penalties, _GLS_WEIGHT * sigma, tol)
        cost = kernels.tour_cost(matrix, current)
        if cost < best_cost - tol:
            best, best_cost = current, cost
    return _result(best, best_cost, iterations, informative, 0, {}, initial, actions)


def tsp_v2_alpha_gls(
    dmat: np.ndarray, hook: Callable[..., Any] | None = None, *, postprocess_mode: str = "none",
    time_budget_ms: float | None = None, template_options: Mapping[str, Any] | None = None,
    capture_merge_sequence: bool = False,
) -> tuple[list[int], dict[str, Any]]:
    """Run alpha-candidate GLS with true-cost polishing and double-bridge kicks."""
    iterations, seed = _budget(template_options, postprocess_mode)
    matrix = _distance_matrix(dmat)
    n = len(matrix)
    tol = float(matrix.max()) * 1e-12
    hook = _classic_alpha_score if hook is None else hook
    graph = kernels.compute_held_karp_alpha_graph(matrix, _K_ALPHA)
    present = kernels.candidate_mask(graph.neighbors)
    sigma = _normalization_scale(matrix, graph.lower_bound)
    penalties = np.zeros(matrix.shape, dtype=np.int32)
    plain_penalties = np.zeros((1, 1), dtype=np.int32)
    rng = np.random.default_rng(seed)
    geometric = kernels.nearest_tour(matrix, matrix)
    alpha = kernels.nearest_tour(matrix, graph.alpha)
    initial = alpha if kernels.tour_cost(matrix, alpha) < kernels.tour_cost(matrix, geometric) else geometric

    def descend(tour, *, penalized=False):
        return kernels.local_search(
            tour, matrix, graph.neighbors, penalties if penalized else plain_penalties,
            _GLS_WEIGHT * sigma if penalized else 0.0, tol, present,
            use_or_opt=True, use_three_opt=not penalized,
        )

    current = best = descend(initial)
    best_cost = kernels.tour_cost(matrix, best)
    stagnation = informative = kicks = 0
    actions = [] if capture_merge_sequence else None
    for iteration in range(iterations):
        right = np.roll(current, -1)
        counts = penalties[current, right]
        features = (
            matrix[current, right] / sigma,
            graph.alpha[current, right] / sigma,
            graph.ranks[current, right] / (_K_ALPHA + 1),
            graph.ranks[right, current] / (_K_ALPHA + 1),
            np.full(n, max(0.0, best_cost - graph.lower_bound) / sigma),
            counts / (1.0 + counts),
            np.full(n, iteration / max(1, iterations - 1)),
            np.full(n, min(stagnation / _STAGNATION_LIMIT, 1.0)),
        )
        action, signal = _penalize(hook, features, current, right, penalties)
        informative += signal
        if actions is not None:
            actions.append(action)
        current = descend(current, penalized=True)
        polished = descend(current)
        cost = kernels.tour_cost(matrix, polished)
        if cost < best_cost - tol:
            best, best_cost = polished, cost
            stagnation = 0
        else:
            stagnation += 1
            if n >= 8 and stagnation % _STAGNATION_LIMIT == 0:
                # A common random offset on four arcs keeps all pieces nonempty.
                cuts = (rng.integers(n) + np.arange(4) * (n // 4)) % n
                current = descend(double_bridge_kick(best, cuts, use_numba=False))
                penalties //= 2
                kicks += 1
                cost = kernels.tour_cost(matrix, current)
                if cost < best_cost - tol:
                    best, best_cost = current, cost
                    stagnation = 0

    diagnostics = {
        "L_1T": graph.lower_bound,
        "ascent_step_budget": graph.ascent_steps,
        "dual_gap_norm": max(0.0, best_cost - graph.lower_bound) / sigma,
        "sum_alpha_norm": float(graph.alpha[best, np.roll(best, -1)].sum() / sigma),
    }
    return _result(best, best_cost, iterations, informative, kicks, diagnostics, initial, actions)


def _register(key, runner, features, seed, description, dependencies):
    hook = HookSpec(_HOOK_NAME, features, "edge_len_norm")
    register_template(TemplateSpec(
        template_id=key[0],
        template_version=key[1],
        problem_family="tsp",
        paradigm="guided_local_search",
        hook_name=hook.name,
        hook_signature=features,
        allowed_postprocess_modes=frozenset({"none"}),
        runner=runner,
        default_task_description=(
            "Return a finite penalty score per tour edge. Larger scores take priority. "
            "Inputs are read-only dimensionless float64 vectors. " + description
        ),
        default_template_program=seed,
        default_baseline_hook_code=seed,
        template_source_sha256=compute_template_source_sha256(
            runner, _budget, _penalize, _result, _score_edges, _immutable_array, _distance_matrix,
            _classic_score, kernels.tour_cost.py_func, kernels.nearest_tour.py_func, *dependencies,
        ),
        advisory_deadline_supported=False,
        protocol_id=TSP_PROTOCOL_ID,
        hook_specs=(hook,),
        baseline_hook_implementations={hook.name: seed},
    ))


_register(
    TSP_NATIVE_RAW_TEMPLATE_KEY, tsp_native_raw_gls, NATIVE_FEATURES, NATIVE_RAW_TSP_SEED,
    "Edge lengths use the initial local optimum's mean edge length. Penalties are p/(1+p).",
    (kernels.geometric_candidates.py_func, kernels._top_neighbors.py_func,
     kernels._symmetric_candidates.py_func, kernels.native_two_opt.py_func,
     kernels._two_opt_move.py_func, kernels._reverse.py_func, kernels._cost.py_func),
)
_register(
    TSP_V2_TEMPLATE_KEY, tsp_v2_alpha_gls, ALPHA_FEATURES, CLASSIC_TSP_V2_PROGRAM,
    "Edge lengths and exact forced-edge alpha use the per-edge dual scale. Ranks are directed "
    "and normalized by 21. The incumbent dual gap uses the same per-edge scale. Penalty, iteration "
    "progress, and stagnation are in [0, 1].",
    (kernels, _normalization_scale, double_bridge_kick, _classic_alpha_score),
)


