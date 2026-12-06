"""Deterministic constructive and guided-insertion templates for TSP."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

import numpy as np

from agent_skill_loop.cvrp_workbench.tsp_obp import solve_tsp_nn

from .contracts import HookSpec
from .templates import TemplateSpec, compute_template_source_sha256, register_template
from .tsp_adapter import TSP_PROTOCOL_ID, _immutable_array

TSP_CONSTRUCTIVE = "tsp_constructive_step"
TSP_GUIDED_INSERTION = "tsp_guided_insertion_2opt"
TSP_GUIDED_INSERTION_KNN = "tsp_guided_insertion_knn_2opt"
TSP_STRONG_COMPARATOR = "tsp_nn_2opt"

_NEXT_CITY = HookSpec("select_next_city", ("current_node", "unvisited_nodes", "distance_matrix"), "unvisited_nodes")
_INSERTION = HookSpec(
    "score_insertion", ("unvisited_nodes", "nearest_tour_distances", "insertion_costs"), "unvisited_nodes",
)

_NN_BASELINE = """def select_next_city(current_node, unvisited_nodes, distance_matrix):
    return -distance_matrix[current_node, unvisited_nodes]
"""
_FARTHEST_BASELINE = """def score_insertion(unvisited_nodes, nearest_tour_distances, insertion_costs):
    return nearest_tour_distances
"""

TSP_MOCK_CANDIDATES_BY_TEMPLATE: dict[str, tuple[str, ...]] = {
    TSP_CONSTRUCTIVE: (
        _NN_BASELINE,
        """def select_next_city(current_node, unvisited_nodes, distance_matrix):
    return distance_matrix[current_node, unvisited_nodes]
""",
    ),
    TSP_GUIDED_INSERTION: (
        _FARTHEST_BASELINE,
        """def score_insertion(unvisited_nodes, nearest_tour_distances, insertion_costs):
    return -nearest_tour_distances
""",
        """def score_insertion(unvisited_nodes, nearest_tour_distances, insertion_costs):
    return -insertion_costs
""",
    ),
}
TSP_MOCK_CANDIDATES_BY_TEMPLATE[TSP_GUIDED_INSERTION_KNN] = TSP_MOCK_CANDIDATES_BY_TEMPLATE[TSP_GUIDED_INSERTION]


def _deadline_reached(deadline: float | None) -> bool:
    return deadline is not None and time.perf_counter() >= deadline


def _choose(hook: Callable[..., Any], *args: Any) -> tuple[int, bool]:
    try:
        scores = np.asarray(hook(*args))
    except ValueError as exc:
        if "read-only" in str(exc) or "cannot set WRITEABLE flag" in str(exc):
            raise ValueError("candidate_mutated_input:TSP hook inputs are immutable") from exc
        raise
    return int(np.argmax(scores)), bool(np.any(scores != scores[0]))


def _tour_length(distance_matrix: np.ndarray, tour: list[int]) -> float:
    return sum(float(distance_matrix[a, b]) for a, b in zip(tour, tour[1:] + tour[:1]))


def _two_opt(
    distance_matrix: np.ndarray, tour: list[int], started: float, deadline: float | None,
    history: list[tuple[float, float]],
) -> int:
    """Apply at most 64 deterministic best-improving exchanges to a closed tour."""
    n = len(tour)
    if n < 4 or _deadline_reached(deadline):
        return 0
    left, right = np.triu_indices(n, k=2)
    valid = (left != 0) | (right != n - 1)
    left, right = left[valid], right[valid]
    tolerance = float(distance_matrix.max()) * 1e-12
    moves = 0
    for _ in range(64):
        if _deadline_reached(deadline):
            break
        nodes = np.asarray(tour)
        a, b = nodes[left], nodes[left + 1]
        c, d = nodes[right], nodes[(right + 1) % n]
        gains = (distance_matrix[a, b] + distance_matrix[c, d]) - (distance_matrix[a, c] + distance_matrix[b, d])
        best = float(gains.max())
        if best <= tolerance or _deadline_reached(deadline):
            break
        choice = int(np.argmax((gains > tolerance) & (gains >= best - tolerance)))
        start, stop = int(left[choice]) + 1, int(right[choice]) + 1
        tour[start:stop] = tour[start:stop][::-1]
        moves += 1
        history.append(((time.perf_counter() - started) * 1000.0, _tour_length(distance_matrix, tour)))
    return moves


def _finish_tour(
    distance_matrix: np.ndarray, tour: list[int], meta: dict[str, Any], started: float,
    deadline: float | None, *, improve: bool, actions: list[int] | list[list[int]] | None,
) -> tuple[list[int], dict[str, Any]]:
    if actions is not None:
        meta.update(first_action=actions[0] if actions else None, construction_actions=actions,
                    pre_postprocess_tour=tour.copy())
    cost = _tour_length(distance_matrix, tour)
    first_feasible_ms = (time.perf_counter() - started) * 1000.0
    history = [(first_feasible_ms, cost)]
    if improve:
        postprocess_started = time.perf_counter()
        meta["two_opt_moves"] = _two_opt(distance_matrix, tour, started, deadline, history)
        meta["postprocess_ms"] = (time.perf_counter() - postprocess_started) * 1000.0
    end_ms = (time.perf_counter() - started) * 1000.0
    budget_exhausted = _deadline_reached(deadline)
    meta.update(
        budget_exhausted=budget_exhausted,
        stop_reason="solve_deadline" if budget_exhausted else "completed",
        first_feasible_ms=round(first_feasible_ms, 4),
        anytime_curve={
            str(checkpoint): next((cost for elapsed, cost in reversed(history) if elapsed <= checkpoint), None)
            if not budget_exhausted or checkpoint <= end_ms else None
            for checkpoint in (10, 25, 100, 250, 500, 1000, 2000)
        },
    )
    return tour, meta


def run_tsp_constructive_step_v1(
    distance_matrix: np.ndarray, hook: Callable[..., Any], *, postprocess_mode: str = "none",
    time_budget_ms: float | None = 500.0, template_options: Mapping[str, Any] | None = None,
    capture_merge_sequence: bool = False,
) -> tuple[list[int], dict[str, Any]]:
    started = time.perf_counter()
    deadline = None if time_budget_ms is None else started + time_budget_ms / 1000.0
    remaining = np.ones(len(distance_matrix), dtype=bool)
    remaining[0] = False
    tour = [0]
    actions: list[int] | None = [] if capture_merge_sequence else None
    meta = {"hook_call_count": 0, "informative_hook_calls": 0}
    for _ in range(len(distance_matrix) - 1):
        if _deadline_reached(deadline):
            break
        unvisited = _immutable_array(np.flatnonzero(remaining))
        chosen, informative = _choose(hook, tour[-1], unvisited, distance_matrix)
        meta["hook_call_count"] += 1
        meta["informative_hook_calls"] += informative
        if _deadline_reached(deadline):
            break
        city = int(unvisited[chosen])
        if actions is not None:
            actions.append(city)
        tour.append(city)
        remaining[city] = False
    # Preserve a feasible incumbent if the last candidate call used up the deadline.
    tour.extend(np.flatnonzero(remaining).tolist())
    return _finish_tour(distance_matrix, tour, meta, started, deadline, improve=False, actions=actions)


def run_tsp_guided_insertion_2opt_v1(
    distance_matrix: np.ndarray, hook: Callable[..., Any], *, postprocess_mode: str = "none",
    time_budget_ms: float | None = 500.0, template_options: Mapping[str, Any] | None = None,
    capture_merge_sequence: bool = False,
) -> tuple[list[int], dict[str, Any]]:
    started = time.perf_counter()
    deadline = None if time_budget_ms is None else started + time_budget_ms / 1000.0
    farthest = int(np.argmax(distance_matrix[0, 1:])) + 1
    tour = [0, farthest]
    remaining = np.ones(len(distance_matrix), dtype=bool)
    remaining[tour] = False
    nearest = np.minimum(distance_matrix[0], distance_matrix[farthest])
    actions: list[list[int]] | None = [] if capture_merge_sequence else None
    meta = {"hook_call_count": 0, "informative_hook_calls": 0}
    for _ in range(len(distance_matrix) - 2):
        if _deadline_reached(deadline):
            break
        unvisited = np.flatnonzero(remaining)
        left = np.asarray(tour)
        right = np.roll(left, -1)
        deltas = (
            distance_matrix[unvisited[:, None], left] + distance_matrix[unvisited[:, None], right]
            - distance_matrix[left, right]
        )
        best_edge = np.argmin(deltas, axis=1)
        insertion_costs = deltas[np.arange(len(unvisited)), best_edge]
        if _deadline_reached(deadline):
            break
        chosen, informative = _choose(hook, *map(_immutable_array, (unvisited, nearest[unvisited], insertion_costs)))
        meta["hook_call_count"] += 1
        meta["informative_hook_calls"] += informative
        if _deadline_reached(deadline):
            break
        city, edge = int(unvisited[chosen]), int(best_edge[chosen])
        if actions is not None:
            actions.append([city, tour[edge], int(right[edge])])
        tour.insert(edge + 1, city)
        remaining[city] = False
        np.minimum(nearest, distance_matrix[city], out=nearest)
    tour.extend(np.flatnonzero(remaining).tolist())
    return _finish_tour(distance_matrix, tour, meta, started, deadline, improve=True, actions=actions)


def _nearest_neighbors(
    distance_matrix: np.ndarray, k: int, deadline: float | None,
) -> np.ndarray | None:
    """Select exactly k neighbors with ascending city IDs breaking cutoff ties."""
    neighbors = np.empty((len(distance_matrix), k), dtype=int)
    for city, distances in enumerate(distance_matrix):
        if _deadline_reached(deadline):
            return None
        row = distances.astype(float, copy=True)
        row[city] = np.inf
        cutoff = np.partition(row, k - 1)[k - 1]
        closer = np.flatnonzero(row < cutoff)
        tied = np.flatnonzero(row == cutoff)[:k - len(closer)]
        neighbors[city] = np.concatenate((closer, tied))
    return neighbors


def _knn_insertion_slots(
    distance_matrix: np.ndarray, cities: np.ndarray, anchors: np.ndarray, visited: np.ndarray,
    predecessors: np.ndarray, successors: np.ndarray, positions: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Evaluate both incident slots of each visited anchor, using tour order for ties."""
    starts = np.concatenate((anchors, predecessors[anchors]), axis=1)
    ends = successors[starts]
    costs = (
        distance_matrix[cities[:, None], starts] + distance_matrix[cities[:, None], ends]
        - distance_matrix[starts, ends]
    )
    costs = np.where(np.tile(visited[anchors], (1, 2)), costs, np.inf)
    best_costs = costs.min(axis=1)
    slots = np.argmin(np.where(costs == best_costs[:, None], positions[starts], len(visited)), axis=1)
    return starts[np.arange(len(cities)), slots], best_costs


def _knn_construct(
    distance_matrix: np.ndarray, neighbors: np.ndarray, hook: Callable[..., Any],
    deadline: float | None, meta: dict[str, Any], actions: list[list[int]] | None,
) -> list[int] | None:
    n = len(distance_matrix)
    cities = np.arange(n)
    farthest = int(np.argmax(distance_matrix[0, 1:])) + 1
    tour = [0, farthest]
    visited = np.zeros(n, dtype=bool)
    visited[tour] = True
    positions = np.zeros(n, dtype=int)
    predecessors = np.zeros(n, dtype=int)
    successors = np.zeros(n, dtype=int)
    predecessors[tour] = successors[tour] = [farthest, 0]
    nearest_city = np.where(distance_matrix[0] <= distance_matrix[farthest], 0, farthest)
    nearest_distances = distance_matrix[cities, nearest_city].copy()
    membership = np.zeros((n, n), dtype=bool)
    membership[cities[:, None], neighbors] = True
    best_start = np.empty(n, dtype=int)
    insertion_costs = np.empty(n, dtype=float)
    dirty = ~visited

    for _ in range(n - 2):
        if _deadline_reached(deadline):
            return None
        unvisited = np.flatnonzero(~visited)
        refresh = unvisited[dirty[unvisited]]
        positions[tour] = cities[:len(tour)]
        anchors = np.column_stack((neighbors[refresh], nearest_city[refresh]))
        best_start[refresh], insertion_costs[refresh] = _knn_insertion_slots(
            distance_matrix, refresh, anchors, visited, predecessors, successors, positions,
        )
        if _deadline_reached(deadline):
            return None
        chosen, informative = _choose(hook, *map(_immutable_array, (
            unvisited, nearest_distances[unvisited], insertion_costs[unvisited],
        )))
        meta["hook_call_count"] += 1
        meta["informative_hook_calls"] += informative
        if _deadline_reached(deadline):
            return None
        city = int(unvisited[chosen])
        left = int(best_start[city])
        right = int(successors[left])
        if actions is not None:
            actions.append([city, left, right])
        tour.insert(int(positions[left]) + 1, city)
        visited[city] = True
        successors[[left, city]] = [city, right]
        predecessors[[city, right]] = [left, city]

        # Only slots touching a replaced edge or a changed nearest-tour anchor can differ.
        distances = distance_matrix[city]
        nearer = (distances < nearest_distances) | ((distances == nearest_distances) & (city < nearest_city))
        dirty = (membership[:, left] | membership[:, right] | membership[:, city] | nearer
                 | (nearest_city == left) | (nearest_city == right))
        nearest_city[nearer] = city
        np.minimum(nearest_distances, distances, out=nearest_distances)
    return tour


def _two_opt_knn(
    distance_matrix: np.ndarray, tour: list[int], neighbors: np.ndarray, deadline: float | None,
    record: Callable[[list[int]], None],
) -> int:
    """Search exchanges for which either added edge joins a listed neighbor."""
    n = len(tour)
    if n < 4 or _deadline_reached(deadline):
        return 0
    positions = np.empty(n, dtype=int)
    left = np.arange(n)[:, None]
    tolerance = float(distance_matrix.max()) * 1e-12
    moves = 0
    for _ in range(64):
        if _deadline_reached(deadline):
            break
        nodes = np.asarray(tour)
        following = np.roll(nodes, -1)
        positions[nodes] = left[:, 0]
        neighbor_positions = positions[neighbors[nodes]]
        right = np.concatenate((neighbor_positions, (np.roll(neighbor_positions, -1, axis=0) - 1) % n), axis=1)
        offsets = (right - left) % n
        legal = (offsets >= 2) & (offsets <= n - 2)
        removed = distance_matrix[nodes, following]
        gains = removed[:, None] + removed[right] - (
            distance_matrix[nodes[:, None], nodes[right]] + distance_matrix[following[:, None], following[right]]
        )
        gains = np.where(legal, gains, -np.inf)
        row, column = np.unravel_index(gains.argmax(), gains.shape)
        if gains[row, column] <= tolerance or _deadline_reached(deadline):
            break
        first, second = sorted((int(row), int(right[row, column])))
        tour[first + 1:second + 1] = tour[first + 1:second + 1][::-1]
        moves += 1
        record(tour)
    return moves


def run_tsp_guided_insertion_knn_2opt_v2(
    distance_matrix: np.ndarray, hook: Callable[..., Any], *, postprocess_mode: str = "none",
    time_budget_ms: float | None = 500.0, template_options: Mapping[str, Any] | None = None,
    capture_merge_sequence: bool = False,
) -> tuple[list[int], dict[str, Any]]:
    started = time.perf_counter()
    deadline = None if time_budget_ms is None else started + time_budget_ms / 1000.0
    # Reserve time to return an already complete tour to the outer evaluator.
    cutoff = None if deadline is None else deadline - min(5.0, time_budget_ms * 0.10) / 1000.0
    n = len(distance_matrix)
    k = min(32, n - 1)
    incumbent = list(range(n))
    incumbent_cost = _tour_length(distance_matrix, incumbent)
    history = [((time.perf_counter() - started) * 1000.0, incumbent_cost)]
    actions: list[list[int]] | None = [] if capture_merge_sequence else None
    meta = {"hook_call_count": 0, "informative_hook_calls": 0, "knn_k": k, "two_opt_moves": 0}

    def record(tour: list[int]) -> None:
        nonlocal incumbent, incumbent_cost
        cost = _tour_length(distance_matrix, tour)
        if cost < incumbent_cost:
            incumbent, incumbent_cost = tour.copy(), cost
            history.append(((time.perf_counter() - started) * 1000.0, cost))

    if n >= 2 and not _deadline_reached(cutoff):
        fallback, _ = solve_tsp_nn(
            distance_matrix, time_budget_ms=None if cutoff is None else (cutoff - time.perf_counter()) * 1000.0,
        )
        if len(fallback) == n:
            record(fallback)
        neighbors = _nearest_neighbors(distance_matrix, k, cutoff)
        if neighbors is not None:
            guided = _knn_construct(distance_matrix, neighbors, hook, cutoff, meta, actions)
            if guided is not None:
                record(guided)
                if actions is not None:
                    meta["pre_postprocess_tour"] = guided.copy()
                postprocess_started = time.perf_counter()
                meta["two_opt_moves"] = _two_opt_knn(distance_matrix, guided, neighbors, cutoff, record)
                meta["postprocess_ms"] = (time.perf_counter() - postprocess_started) * 1000.0

    if actions is not None:
        meta.setdefault("pre_postprocess_tour", incumbent.copy())
        meta.update(first_action=actions[0] if actions else None, construction_actions=actions)
    returned_at = time.perf_counter()
    overrun = deadline is not None and returned_at >= deadline
    truncated = cutoff is not None and returned_at >= cutoff
    meta.update(
        budget_exhausted=overrun,
        stop_reason="solve_deadline" if overrun else "anytime_safety_exit" if truncated else "completed",
        voluntary_anytime_return=truncated and not overrun,
        local_search_truncated=truncated,
        return_margin_ms=None if deadline is None else (deadline - returned_at) * 1000.0,
        first_feasible_ms=round(history[0][0], 4),
        anytime_curve={
            str(checkpoint): next((cost for elapsed, cost in reversed(history) if elapsed <= checkpoint), None)
            for checkpoint in (10, 25, 100, 250, 500, 1000, 2000)
        },
    )
    return incumbent, meta


def _register(
    template_id: str, paradigm: str, spec: HookSpec, runner: Callable[..., Any], baseline: str, task: str,
) -> None:
    register_template(TemplateSpec(
        template_id=template_id,
        template_version="v1",
        problem_family="tsp",
        paradigm=paradigm,
        hook_name=spec.name,
        hook_signature=spec.signature,
        allowed_postprocess_modes=frozenset({"none"}),
        runner=runner,
        default_task_description=task,
        default_template_program=baseline,
        default_baseline_hook_code=baseline,
        template_source_sha256=compute_template_source_sha256(
            runner, _deadline_reached, _immutable_array, _choose, _tour_length, _finish_tour, _two_opt,
        ),
        protocol_id=TSP_PROTOCOL_ID,
        hook_specs=(spec,),
        baseline_hook_implementations={spec.name: baseline},
    ))


_register(
    TSP_CONSTRUCTIVE, "sequential_construct", _NEXT_CITY, run_tsp_constructive_step_v1, _NN_BASELINE,
    "Score each unvisited city from the current city and the read-only distance matrix. "
    "Return one finite score per city. Higher scores win, with ties broken by ascending city ID. "
    "The runner starts at city 0 and the tsp_nn baseline uses negative distance. "
    "Avoid np.ix_ and np.fill_diagonal (not in AST whitelist); use broadcast indexing distance_matrix[nodes[:, None], nodes[None, :]] and np.where(np.eye(k, dtype=bool), ...).",
)
_register(
    TSP_GUIDED_INSERTION, "insertion", _INSERTION, run_tsp_guided_insertion_2opt_v1, _FARTHEST_BASELINE,
    "Score each unvisited city using its distance to the closest tour city and the cost of its cheapest insertion. "
    "Return one finite score per city. Higher scores win, with ties broken by ascending city ID. "
    "The runner seeds the tour with city 0 and its farthest city, inserts at the cheapest edge, and applies bounded 2-opt. "
    f"The baseline uses farthest insertion. The workbench comparator is {TSP_STRONG_COMPARATOR}.",
)
register_template(TemplateSpec(
    template_id=TSP_GUIDED_INSERTION_KNN,
    template_version="v2",
    problem_family="tsp",
    paradigm="insertion",
    hook_name=_INSERTION.name,
    hook_signature=_INSERTION.signature,
    allowed_postprocess_modes=frozenset({"none"}),
    runner=run_tsp_guided_insertion_knn_2opt_v2,
    default_task_description=(
        "Score each unvisited city from its distance to the closest tour city and the cheapest insertion "
        "among slots incident to its k nearest neighbors already in the tour or its nearest tour city. "
        "The runner uses k = min(32, number of cities - 1). Return one finite score per city. "
        "Higher scores win, with ties broken by ascending city ID. The runner applies neighbor-list 2-opt "
        "and returns the best complete tour it has found before the solve deadline."
    ),
    default_template_program=_FARTHEST_BASELINE,
    default_baseline_hook_code=_FARTHEST_BASELINE,
    template_source_sha256=compute_template_source_sha256(
        run_tsp_guided_insertion_knn_2opt_v2, _nearest_neighbors, _knn_insertion_slots,
        _knn_construct, _two_opt_knn, solve_tsp_nn, _deadline_reached, _choose, _immutable_array, _tour_length,
    ),
    protocol_id=TSP_PROTOCOL_ID,
    hook_specs=(_INSERTION,),
    baseline_hook_implementations={_INSERTION.name: _FARTHEST_BASELINE},
))
