"""Iteration-budgeted SISR with independently programmable ruin and recreate."""

from __future__ import annotations

import math
import operator
import time
from dataclasses import dataclass
from fractions import Fraction
from itertools import chain
from typing import Any, Callable, Mapping, Sequence

import numpy as np

from agent_skill_loop.cvrp_workbench.protocol import normalize_routes

from . import _sisr_kernels as kernels
from .contracts import HookSpec
from .templates import TemplateSpec, compute_template_source_sha256, register_template, run_cvrp_parallel_merge_static_v1

try:
    from numba import njit
except ImportError:  # Numba is optional for non-benchmark installations.
    njit = None


SISR_TEMPLATE_KEY = ("cvrp_sisr_dual", "v1")
DEFAULT_SEED = 20261124
_EPS = 1e-12
_RUIN = HookSpec(
    "score_ruin_nodes",
    ("radial_norm", "removal_saving_norm", "route_detour_norm", "route_shell_excess",
     "route_load_frac", "route_size_frac", "iter_frac", "stag_ratio"),
    "radial_norm",
)
_RECREATE = HookSpec(
    "score_recreate_action",
    ("insert_delta_norm", "regret2_norm", "detour_delta_norm", "radius_ext_norm",
     "customer_radial_norm", "route_load_after_frac", "is_new_route", "fleet_slack"),
    "insert_delta_norm",
)


def score_ruin_nodes(
    radial_norm, removal_saving_norm, route_detour_norm, route_shell_excess,
    route_load_frac, route_size_frac, iter_frac, stag_ratio,
):
    return removal_saving_norm + 0.35 * route_detour_norm + 0.35 * route_shell_excess


def score_recreate_action(
    insert_delta_norm, regret2_norm, detour_delta_norm, radius_ext_norm,
    customer_radial_norm, route_load_after_frac, is_new_route, fleet_slack,
):
    return 0.7 * regret2_norm - insert_delta_norm - 1.5 * is_new_route


_RUIN_CODE = (
    f"def {_RUIN.name}({', '.join(_RUIN.signature)}):\n"
    "    return removal_saving_norm + 0.35 * route_detour_norm + 0.35 * route_shell_excess\n"
)
_RECREATE_CODE = (
    f"def {_RECREATE.name}({', '.join(_RECREATE.signature)}):\n"
    "    return 0.7 * regret2_norm - insert_delta_norm - 1.5 * is_new_route\n"
)
MANUAL_SISR_PROGRAM = _RUIN_CODE + "\n" + _RECREATE_CODE
_MANUAL_HOOKS = {_RUIN.name: score_ruin_nodes, _RECREATE.name: score_recreate_action}


def _shortest_depot_radii(dmat: np.ndarray) -> np.ndarray:
    """Dense Dijkstra also handles integer rounding that breaks the metric."""
    radii = dmat[0].copy()
    settled = np.full(len(radii), np.inf)
    settled[0] = 0.0
    for _ in range(1, len(radii)):
        node = np.argmin(np.where(settled == np.inf, radii, np.inf))
        settled[node] = radii[node]
        radii = np.minimum(radii, radii[node] + dmat[node])
    return radii


@dataclass(frozen=True)
class _RadialLayers:
    radii: np.ndarray
    node_level: np.ndarray
    widths: np.ndarray
    lower_crossings: np.ndarray

    @classmethod
    def build(cls, radii: np.ndarray, demands: np.ndarray, capacity: float) -> _RadialLayers:
        levels, node_level = np.unique(radii, return_inverse=True)
        load_limit = Fraction(str(capacity))
        tolerance = load_limit * Fraction(_EPS)
        weights = [Fraction() for _ in levels]
        for level, demand in zip(node_level, demands, strict=True):
            weights[level] += Fraction(str(demand))
        lower_crossings = np.empty(len(levels) - 1, dtype=np.int64)
        outside = Fraction()
        for level in range(len(levels) - 1, 0, -1):
            outside += weights[level]
            full, remainder = divmod(outside, load_limit)
            # A scaled decimal can land just above an integral load. Use the
            # capacity feasibility tolerance there, retaining every positive
            # load below the first full vehicle.
            lower_crossings[level - 1] = full + (remainder > (tolerance if full else 0))
        return cls(radii, node_level, np.diff(levels), lower_crossings)

    def shell_excess(self, route_levels: np.ndarray) -> np.ndarray:
        counts = np.bincount(route_levels, minlength=len(self.widths) + 1)
        crossings = np.cumsum(counts[::-1])[::-1][1:]
        slack = np.divide(
            np.maximum(crossings - self.lower_crossings, 0), crossings,
            out=np.zeros_like(self.widths), where=crossings > 0,
        )
        prefix = np.concatenate(([0.0], np.cumsum(2.0 * self.widths * slack)))
        return prefix[route_levels]


def _flatten(routes: Sequence[Sequence[int]]) -> tuple[np.ndarray, np.ndarray]:
    offsets = np.empty(len(routes) + 1, dtype=np.int64)
    offsets[0] = 0
    np.cumsum([len(route) for route in routes], out=offsets[1:])
    nodes = np.fromiter(chain.from_iterable(routes), dtype=np.int64, count=int(offsets[-1]))
    return nodes, offsets


def _edge_columns(nodes: np.ndarray, offsets: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    prev = np.roll(nodes, 1)
    prev[offsets[:-1]] = 0
    nxt = np.roll(nodes, -1)
    nxt[offsets[1:] - 1] = 0
    return prev, nxt


def _route_lengths(
    dmat: np.ndarray, nodes: np.ndarray, offsets: np.ndarray, nxt: np.ndarray,
) -> np.ndarray:
    starts = offsets[:-1]
    return np.add.reduceat(dmat[nodes, nxt], starts) + dmat[0, nodes[starts]]


def compute_theorem_a_diagnostics(
    dmat: np.ndarray, demands: np.ndarray, capacity: float, routes: Sequence[Sequence[int]],
) -> dict[str, float]:
    """Return the radial bounds and decomposition in input distance units.

    Shares are fractions of the excess above the layered radial bound.
    Shortest-path radii make the decomposition valid with rounded distances.
    """
    dmat = np.asarray(dmat, dtype=np.float64)
    demands = np.asarray(demands, dtype=np.float64)
    radii = _shortest_depot_radii(dmat)
    layers = _RadialLayers.build(radii, demands, capacity)
    nodes, offsets = _flatten([route[1:-1] for route in normalize_routes(routes)])
    if nodes.size:
        _, nxt = _edge_columns(nodes, offsets)
        lengths = _route_lengths(dmat, nodes, offsets, nxt)
        route_levels = np.maximum.reduceat(layers.node_level[nodes], offsets[:-1])
        route_radii = np.maximum.reduceat(radii[nodes], offsets[:-1])
        detour = float(np.maximum(lengths - 2.0 * route_radii, 0.0).sum())
        shell = float(layers.shell_excess(route_levels).sum())
    else:
        detour = shell = 0.0
    excess = detour + shell
    return {
        "R_hrk": float(2.0 * np.dot(radii, demands / capacity)),
        "R_layer": float(2.0 * np.dot(layers.widths, layers.lower_crossings)),
        "total_detour_excess": detour,
        "total_shell_excess": shell,
        "detour_share": detour / excess if excess else 0.0,
        "shell_share": shell / excess if excess else 0.0,
    }


def _hook_scores(hook: Callable[..., Any], columns: np.ndarray) -> np.ndarray:
    # The immutable bytes owner also prevents restoring WRITEABLE on a view.
    immutable = np.frombuffer(columns.tobytes(), dtype=np.float64).reshape(columns.shape)
    scores = np.asarray(hook(*immutable))
    if scores.shape != (columns.shape[1],) or scores.dtype.kind not in "iuf":
        raise ValueError(f"invalid_return:expected_numeric_scores_shape=({columns.shape[1]},)")
    scores = scores.astype(np.float64, copy=False)
    if not np.isfinite(scores).all():
        raise ValueError("nonfinite_hook_scores")
    return scores


def _stable_scores(scores: np.ndarray) -> np.ndarray:
    # Center before treating numerical near-ties alike. A large constant
    # added by a hook should not suppress the priority differences.
    low, high = float(scores.min()), float(scores.max())
    center = 0.5 * low + 0.5 * high
    scale = max(high - center, center - low)
    return np.round((scores - center) / scale, 12) if scale else scores


@dataclass
class _RouteState:
    owner: np.ndarray
    position: np.ndarray
    columns: np.ndarray
    cost: float

    @classmethod
    def build(
        cls, routes: list[list[int]], dmat: np.ndarray, demands: np.ndarray, layers: _RadialLayers,
    ) -> _RouteState:
        nodes, offsets = _flatten(routes)
        starts = offsets[:-1]
        sizes = np.diff(offsets)
        prev, nxt = _edge_columns(nodes, offsets)
        lengths = _route_lengths(dmat, nodes, offsets, nxt)
        route_levels = np.maximum.reduceat(layers.node_level[nodes], starts)
        route_radii = np.maximum.reduceat(layers.radii[nodes], starts)
        loads = np.add.reduceat(demands[nodes], starts)
        route_ids = np.repeat(np.arange(len(routes)), sizes)
        n = len(nodes)
        owner = np.full(n + 1, -1, dtype=np.int64)
        owner[nodes] = route_ids
        position = np.empty(n + 1, dtype=np.int64)
        position[nodes] = np.arange(n) - starts[route_ids]
        columns = np.empty((8, n), dtype=np.float64)
        columns[0] = layers.radii[1:]
        columns[1, nodes - 1] = dmat[prev, nodes] + dmat[nodes, nxt] - dmat[prev, nxt]
        columns[2] = np.maximum(lengths - 2.0 * route_radii, 0.0)[owner[1:]]
        columns[3] = layers.shell_excess(route_levels)[owner[1:]]
        columns[4] = loads[owner[1:]]
        columns[5] = sizes[owner[1:]] / n
        return cls(owner, position, columns, float(lengths.sum()))


def _remove_string(
    route: list[int], center: int, size: int, rng: np.random.Generator,
) -> tuple[list[int], list[int]]:
    length = len(route)
    # Choose a small preserved gap, then choose a side containing the center.
    gap = 0
    if size >= 2 and size < length and rng.random() < 0.5:
        gap = int(rng.integers(1, min(3, length - size) + 1))
    span = size + gap
    first = max(0, center - span + 1)
    last = min(center, length - span)
    start = int(rng.integers(first, last + 1))
    if gap:
        # A preserved middle block must have at least one removal on each side.
        offset = center - start
        cuts = [cut for cut in range(1, size) if not cut <= offset < cut + gap]
        if cuts:
            middle = start + cuts[int(rng.integers(len(cuts)))]
            end = start + span
            return (
                route[:start] + route[middle:middle + gap] + route[end:],
                route[start:middle] + route[middle + gap:end],
            )
        start = int(rng.integers(max(0, center - size + 1), min(center, length - size) + 1))
    return route[:start] + route[start + size:], route[start:start + size]


def _ruin(
    routes: list[list[int]], state: _RouteState, anchor: int, q: int,
    neighbors: np.ndarray, dmat: np.ndarray, rng: np.random.Generator,
) -> tuple[list[list[int]], list[int], set[int]]:
    ruined = routes.copy()
    removed: list[int] = []
    touched: set[int] = set()
    max_string = min(10, max(2, (q + 2) // 3))
    centers = chain((anchor,), neighbors[anchor])
    for node in centers:
        route_id = int(state.owner[node])
        if route_id in touched:
            continue
        touched.add(route_id)
        limit = min(len(ruined[route_id]), q - len(removed), max_string)
        size = int(rng.integers((limit + 1) // 2, limit + 1))
        ruined[route_id], string = _remove_string(ruined[route_id], int(state.position[node]), size, rng)
        removed.extend(string)
        if len(removed) == q:
            break
    while len(removed) < q:
        # More customers can be needed than fit in one string per nearby route.
        # Extend the search spatially, favoring routes untouched by this ruin.
        _, _, route_id, pos = min(
            (idx in touched, round(float(dmat[anchor, node]), 12), idx, pos)
            for idx, route in enumerate(ruined) for pos, node in enumerate(route)
        )
        touched.add(route_id)
        size = min(len(ruined[route_id]), q - len(removed), max_string)
        ruined[route_id], string = _remove_string(ruined[route_id], pos, size, rng)
        removed.extend(string)
    dirty: set[int] = set()
    remaining = []
    for route_id, route in enumerate(ruined):
        if route:
            if route_id in touched:
                dirty.add(len(remaining))
            remaining.append(route)
    return remaining, sorted(removed), dirty


def _refresh_insertions(dmat, demands, pending, alive, route, load, dst, deltas, positions):
    for idx in range(len(pending)):
        node = pending[idx]
        if not alive[idx]:
            continue
        best = np.inf
        best_pos = 0
        if load + demands[node] <= 1.0 + _EPS:
            prev = 0
            for pos in range(len(route) + 1):
                nxt = route[pos] if pos < len(route) else 0
                delta = dmat[prev, node] + dmat[node, nxt] - dmat[prev, nxt]
                if delta < best - _EPS:
                    best, best_pos = delta, pos
                prev = nxt
        deltas[idx, dst] = best
        positions[idx, dst] = best_pos


if njit is not None:
    _refresh_insertions_jit = njit(cache=True, nogil=True)(_refresh_insertions)
else:
    _refresh_insertions_jit = _refresh_insertions


def _insertion_actions(deltas, alive, pending, singleton, loads, radii, demands, depot_radii,
                       route_count, target, features, customer_ids, destinations):
    exact = target > 0
    slack = (target - route_count) / target if exact else 0.0
    count = 0
    for idx in range(len(pending)):
        if not alive[idx]:
            continue
        best = second = third = np.inf
        r1 = r2 = r3 = -1
        for dst in range(route_count):
            delta = deltas[idx, dst]
            if delta < best - _EPS:
                third, r3 = second, r2
                second, r2 = best, r1
                best, r1 = delta, dst
            elif delta < second - _EPS:
                third, r3 = second, r2
                second, r2 = delta, dst
            elif delta < third - _EPS:
                third, r3 = delta, dst
        new_allowed = not exact or route_count < target or r1 == -1
        new_delta = singleton[idx]
        regret = 0.0
        if new_allowed and new_delta < best:
            if r1 >= 0:
                regret = best - new_delta
        else:
            runner_up = min(second, new_delta) if new_allowed else second
            if np.isfinite(runner_up):
                regret = max(0.0, runner_up - best)
        node = pending[idx]
        for dst in (r1, r2, r3, route_count if new_allowed else -1):
            if dst < 0:
                continue
            new = dst == route_count
            delta = new_delta if new else deltas[idx, dst]
            extension = 2.0 * max(0.0, depot_radii[node] - radii[dst])
            features[count, 0] = delta
            features[count, 1] = regret
            features[count, 2] = delta - extension
            features[count, 3] = extension
            features[count, 4] = depot_radii[node]
            features[count, 5] = loads[dst] + demands[node]
            features[count, 6] = new
            features[count, 7] = slack
            customer_ids[count] = idx
            destinations[count] = dst
            count += 1
    return count


if njit is not None:
    _insertion_actions_jit = njit(cache=True, nogil=True)(_insertion_actions)
else:
    _insertion_actions_jit = _insertion_actions


def _recreate(
    routes: list[list[int]], removed: list[int], dirty: set[int],
    dmat: np.ndarray, demands: np.ndarray, radii: np.ndarray, target: int | None,
    hook: Callable[..., Any], use_numba: bool, capture_choice: bool,
) -> tuple[int, list[int] | None]:
    q = len(removed)
    slots = len(routes) + q + 1
    pending = np.asarray(removed, dtype=np.int64)
    alive = np.ones(q, dtype=np.bool_)
    deltas = np.empty((q, slots), dtype=np.float64)
    positions = np.empty((q, slots), dtype=np.int64)
    loads = np.zeros(slots, dtype=np.float64)
    route_radii = np.zeros(slots, dtype=np.float64)
    features = np.empty((4 * q, 8), dtype=np.float64)
    customer_ids = np.empty(4 * q, dtype=np.int64)
    destinations = np.empty(4 * q, dtype=np.int64)
    singleton = 2.0 * dmat[0, pending]
    refresh = _refresh_insertions_jit if use_numba else _refresh_insertions
    actions = _insertion_actions_jit if use_numba else _insertion_actions
    flat, offsets = _flatten(routes)
    for dst, (start, end) in enumerate(zip(offsets[:-1], offsets[1:])):
        seq = flat[start:end]
        loads[dst] = demands[seq].sum()
        route_radii[dst] = radii[seq].max()
        refresh(dmat, demands, pending, alive, seq, loads[dst], dst, deltas, positions)
    candidate_count = 0
    first_choice = None
    for step in range(q):
        route_count = len(routes)
        count = actions(deltas, alive, pending, singleton, loads, route_radii, demands,
                        radii, route_count, target or 0, features, customer_ids, destinations)
        selected = int(np.argmax(_stable_scores(_hook_scores(hook, features[:count].T))))
        candidate_count += count
        idx, dst = int(customer_ids[selected]), int(destinations[selected])
        node = int(pending[idx])
        alive[idx] = False
        if dst == route_count:
            routes.append([])
            pos = 0
        else:
            routes[dst] = routes[dst].copy()
            pos = int(positions[idx, dst])
        routes[dst].insert(pos, node)
        if step == 0 and capture_choice:
            first_choice = [node, dst if dst < route_count else -1, pos]
        loads[dst] += demands[node]
        route_radii[dst] = max(route_radii[dst], radii[node])
        dirty.add(dst)
        if step + 1 < q:
            seq = np.asarray(routes[dst], dtype=np.int64)
            refresh(dmat, demands, pending, alive, seq, loads[dst], dst, deltas, positions)
    return candidate_count, first_choice


def _cw_priority(dmat, demands, capacity, i_idx, j_idx):
    return np.round(dmat[0, i_idx] + dmat[0, j_idx] - dmat[i_idx, j_idx], 12)


def run_cvrp_sisr_dual_v1(
    distance_matrix: np.ndarray,
    demands: np.ndarray,
    capacity: float,
    hooks: Mapping[str, Callable[..., Any]],
    *,
    postprocess_mode: str = "none",
    time_budget_ms: float | None = None,
    template_options: Mapping[str, Any] | None = None,
    capture_merge_sequence: bool = False,
) -> tuple[list[list[int]], dict[str, Any]]:
    """Run fixed SISR work with the local search embedded in the template."""
    if postprocess_mode != "none":
        raise ValueError(f"unsupported_postprocess_mode:{postprocess_mode}")
    deadline_start = time.perf_counter()
    opts = template_options or {}
    budget_ms = opts.get("time_budget_ms", time_budget_ms)
    if budget_ms is not None and (not math.isfinite(budget_ms) or budget_ms < 0):
        raise ValueError("invalid_time_budget_ms")
    deadline = None if budget_ms is None else deadline_start + budget_ms / 1000.0
    max_iterations = operator.index(opts.get("max_iterations", 200))
    if max_iterations < 0:
        raise ValueError("invalid_max_iterations")
    fleet_mode = opts.get("fleet_mode", "free_fleet")
    if fleet_mode not in {"free_fleet", "exact_k"}:
        raise ValueError(f"invalid_fleet_mode:{fleet_mode}")
    exact = fleet_mode == "exact_k"
    use_numba = bool(opts.get("use_numba", True))
    raw_dmat = np.asarray(distance_matrix, dtype=np.float64)
    raw_demands = np.asarray(demands, dtype=np.float64)
    n = len(raw_dmat) - 1
    targets = opts.get("target_k")
    if exact and targets is None:
        raise ValueError("exact_k_requires_target_k")
    target = operator.index(targets) if exact else None
    if exact and not ((n == 0 and target == 0) or 1 <= target <= n):
        raise ValueError("invalid_target_k")
    if (raw_dmat.ndim != 2 or raw_dmat.shape != (n + 1, n + 1)
            or raw_demands.shape != (n + 1,) or not np.isfinite(raw_dmat).all()
            or np.any(raw_dmat < 0) or not math.isfinite(capacity) or capacity <= 0
            or not np.isfinite(raw_demands).all() or np.any(raw_demands < 0)
            or raw_demands[0] != 0 or np.any(raw_demands / capacity > 1.0 + _EPS)):
        raise ValueError("invalid_cvrp_inputs")
    if not n:
        return [], {"iterations_completed": 0, "hook_call_count": 0, "tour_length": 0.0,
                    "budget_exhausted": False, "stop_reason": "empty_instance"}

    # The mean direct depot edge provides a fixed per-instance length unit.
    # All pruning, moves, hook features and acceptance use dimensionless lengths.
    d_bar = float(np.mean(raw_dmat[0, 1:])) or float(raw_dmat.max()) or 1.0
    dmat = np.ascontiguousarray(raw_dmat / d_bar)
    demand_fractions = np.ascontiguousarray(raw_demands / capacity)
    radii = _shortest_depot_radii(dmat)
    layers = _RadialLayers.build(radii, raw_demands, capacity)
    neighbors = kernels.build_neighbors(dmat)
    initial, cw_meta = run_cvrp_parallel_merge_static_v1(dmat, demand_fractions, 1.0, _cw_priority)
    current = kernels.local_search(
        [route[1:-1] for route in initial], dmat, demand_fractions, 1.0, neighbors,
        exact_k=exact, use_numba=use_numba,
    )
    if exact and len(current) != target:
        current = kernels.repair_exact_k(current, dmat, raw_demands, capacity, target)
        current = kernels.local_search(
            current, dmat, demand_fractions, 1.0, neighbors, exact_k=True, use_numba=use_numba,
        )
    state = _RouteState.build(current, dmat, demand_fractions, layers)
    best, best_cost = current, state.cost
    ruin_hook, recreate_hook = hooks[_RUIN.name], hooks[_RECREATE.name]
    rng = np.random.default_rng(operator.index(opts.get("seed", DEFAULT_SEED)))
    q_max = min(48, max(1, int(0.20 * n)), n - 1)
    q_min = min(q_max, max(8, int(0.06 * n)))
    iterations = hook_calls = candidate_count = stagnation = failed_repairs = 0
    timed_out = False
    trace: dict[str, Any] = {}
    if capture_merge_sequence:
        trace = {"first_ruin_set": [], "first_recreate_choice": None, "merge_sequence": []}
    for iteration in range(max_iterations if q_max else 0):
        if deadline is not None and time.perf_counter() >= deadline:
            timed_out = True
            break
        fraction = iteration / max(1, max_iterations - 1)
        state.columns[6] = fraction
        state.columns[7] = min(1.0, stagnation / max(1, max_iterations))
        scores = _stable_scores(_hook_scores(ruin_hook, state.columns))
        ranking = np.argsort(-scores, kind="stable")
        if rng.random() < 0.35:
            rank = min(n - 1, int(rng.geometric(0.16)) - 1)
        else:
            rank = int(n * rng.random() ** 3)
        anchor = int(ranking[rank]) + 1
        q = int(rng.integers(q_min, q_max + 1))
        candidate, removed, dirty = _ruin(current, state, anchor, q, neighbors, dmat, rng)
        count, first = _recreate(candidate, removed, dirty, dmat, demand_fractions, radii,
                                 target, recreate_hook, use_numba, capture_merge_sequence and iteration == 0)
        if capture_merge_sequence and iteration == 0:
            trace.update(first_ruin_set=removed, first_ruin_anchor=anchor, first_recreate_choice=first)
        iterations += 1
        hook_calls += 1 + q
        candidate_count += count
        stagnation += 1
        if exact and len(candidate) != target:
            try:
                candidate = kernels.repair_exact_k(candidate, dmat, raw_demands, capacity, target)
            except ValueError:
                failed_repairs += 1
                continue
            dirty = None  # A repair can change any route and its index.
        candidate = kernels.local_search(
            candidate, dmat, demand_fractions, 1.0, neighbors, dirty_routes=dirty,
            exact_k=exact, use_numba=use_numba,
        )
        proposal = _RouteState.build(candidate, dmat, demand_fractions, layers)
        # Record-to-record travel. The threshold in input units is d_bar times
        # the dimensionless schedule below.
        threshold = 0.85 * (1.0 - fraction) ** 2 + 0.025
        if proposal.cost <= best_cost + threshold + _EPS:
            current, state = candidate, proposal
        if proposal.cost < best_cost - _EPS:
            best, best_cost = candidate, proposal.cost
            stagnation = 0
    result = normalize_routes(best)
    objective = math.fsum(raw_dmat[a, b] for route in result for a, b in zip(route[:-1], route[1:]))
    return result, {
        "iterations_completed": iterations,
        "merges_applied": cw_meta["merges_applied"],
        "hook_call_count": hook_calls,
        "candidate_pair_count": candidate_count,
        "rejected_fleet_repairs": failed_repairs,
        "tour_length": objective,
        "budget_exhausted": timed_out,
        "stop_reason": "time_budget_exhausted" if timed_out else "iteration_budget",
        **trace,
    }


def solve_sisr(
    dmat: np.ndarray, demands: np.ndarray, capacity: float, *,
    program: str | Mapping[str, Callable[..., Any]] = MANUAL_SISR_PROGRAM,
    max_iterations: int = 200, fleet_mode: str = "free_fleet", target_k: int | None = None,
    seed: int = DEFAULT_SEED, use_numba: bool = True, time_budget_ms: float | None = None,
) -> list[list[int]]:
    """Solve CVRP from a distance matrix using the registered dual-hook engine."""
    if isinstance(program, str):
        if program == MANUAL_SISR_PROGRAM:
            hooks = _MANUAL_HOOKS
        else:
            from .planner import parse_hook_candidate
            from .runtime import compile_hook_bundle

            hooks = compile_hook_bundle((_RUIN, _RECREATE), parse_hook_candidate(*SISR_TEMPLATE_KEY, program))
    else:
        hooks = program
    routes, _ = run_cvrp_sisr_dual_v1(
        dmat, demands, capacity, hooks, time_budget_ms=time_budget_ms,
        template_options={"max_iterations": max_iterations, "fleet_mode": fleet_mode, "target_k": target_k,
                          "seed": seed, "use_numba": use_numba},
    )
    return routes


register_template(TemplateSpec(
    template_id=SISR_TEMPLATE_KEY[0],
    template_version=SISR_TEMPLATE_KEY[1],
    problem_family="cvrp",
    paradigm="ruin_recreate",
    hook_name=_RUIN.name,
    hook_signature=_RUIN.signature,
    allowed_postprocess_modes=frozenset({"none"}),
    runner=run_cvrp_sisr_dual_v1,
    default_task_description=(
        "Prioritize ruin anchors and feasible recreate actions for a CVRP SISR solver. "
        "Each input is a read-only 1D float64 vector of dimensionless features. "
        "Ruin vectors align with customer IDs 1 through n. Recreate exposes the best insertions "
        "into up to three feasible existing routes per customer and an eligible new route. Regret "
        "is the second-best minus best eligible insertion cost, or zero for a single choice. "
        "Return one finite score per entry. Higher scores are preferred."
    ),
    default_template_program=MANUAL_SISR_PROGRAM,
    default_baseline_hook_code=_RUIN_CODE,
    template_source_sha256=compute_template_source_sha256(
        run_cvrp_sisr_dual_v1, _RadialLayers, _RouteState, _shortest_depot_radii, _flatten, _edge_columns,
        _route_lengths, _hook_scores, _stable_scores, _remove_string, _ruin, _recreate, _insertion_actions,
        _refresh_insertions, _cw_priority, run_cvrp_parallel_merge_static_v1, kernels,
    ),
    hook_specs=(_RUIN, _RECREATE),
    baseline_hook_implementations={_RUIN.name: _RUIN_CODE, _RECREATE.name: _RECREATE_CODE},
))
