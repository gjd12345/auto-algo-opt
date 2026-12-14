"""CVRP SISR v2 with dimensionless hooks and feasible incumbent tracking."""

from __future__ import annotations

import ast
import hashlib
import json
import math
import operator
import time
from functools import lru_cache
from types import SimpleNamespace

import numpy as np

from agent_skill_loop.cvrp_workbench.protocol import normalize_routes
from agent_skill_loop.cvrp_workbench.solvers import solve_cw_parallel_merge

from . import _sisr_v2_kernels as kernels
from ._sisr_kernels import _best_insert, _distance, _remove_delta, repair_exact_k
from .contracts import HookSpec
from .cvrp_sisr import (
    DEFAULT_SEED,
    _cw_priority,
    _edge_columns,
    _flatten,
    _hook_scores,
    _RadialLayers,
    _route_lengths,
    _ruin,
    _shortest_depot_radii,
    _stable_scores,
    run_cvrp_parallel_merge_static_v1,
)
from .runtime import compile_hook_bundle

DEV_SUITE = "cvrp_v2_dev_30"
SELECT_SUITE = "cvrp_v2_select_36"
HARD_LARGE_SUITE = "cvrp_hard_large_60"
GENERATED_SUITES = frozenset((DEV_SUITE, SELECT_SUITE, HARD_LARGE_SUITE))
_RUIN = HookSpec(
    "score_ruin_nodes",
    ("radial_norm", "removal_saving_norm", "route_detour_norm", "route_angular_detour_norm",
     "route_shell_excess", "route_slack_norm", "scale_m_norm", "fleet_rho_q", "iter_frac", "stag_ratio"),
    "radial_norm",
)
_RECREATE = HookSpec(
    "score_recreate_action",
    ("delta_len_norm", "regret2_norm", "marginal_detour_norm", "radius_increase_norm",
     "radial_norm", "after_load_frac", "overload_frac", "is_new_route", "fleet_slack_frac"),
    "delta_len_norm",
)


def _program(ruin, recreate):
    return (
        f"def {_RUIN.name}({', '.join(_RUIN.signature)}):\n    return {ruin}\n\n"
        f"def {_RECREATE.name}({', '.join(_RECREATE.signature)}):\n    return {recreate}\n"
    )


CLASSIC_SISR_V2_PROGRAM = _program(
    "radial_norm * 0.0",
    "0.7 * regret2_norm - delta_len_norm",
)
THEOREM_A2_ANALYTICAL_PROGRAM = _program(
    "removal_saving_norm + 0.5 * route_detour_norm + 0.4 * route_angular_detour_norm"
    " + 0.65 * route_shell_excess / (1.0 + 0.05 * scale_m_norm)"
    " + 0.20 * (fleet_rho_q - 1.0 + route_slack_norm)",
    "0.8 * regret2_norm - 0.85 * marginal_detour_norm - 1.8 * radius_increase_norm"
    " + 0.06 * after_load_frac - 0.15 * overload_frac - 0.20 * is_new_route",
)


@lru_cache(maxsize=128)
def compile_program(program: str):
    if not isinstance(program, str) or len(program.encode("utf-8")) > 100_000:
        raise ValueError("invalid_cvrp_v2_program")
    imports, definitions = [], {}
    for node in ast.parse(program).body:
        source = ast.get_source_segment(program, node)
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(source)
        elif isinstance(node, ast.FunctionDef) and not node.decorator_list and node.name not in definitions:
            definitions[node.name] = source
        else:
            raise ValueError("invalid_hook_bundle_program")
    return compile_hook_bundle(
        (_RUIN, _RECREATE),
        {name: "\n".join((*imports, source)) + "\n" for name, source in definitions.items()},
    )


def _route_state(routes, d, weights, layers, target, fraction, stagnation):
    nodes, offsets = _flatten(routes)
    starts = offsets[:-1]
    sizes = np.diff(offsets)
    prev, nxt = _edge_columns(nodes, offsets)
    lengths = _route_lengths(d, nodes, offsets, nxt)
    radii = layers.radii
    outer = np.maximum.reduceat(layers.node_level[nodes], starts)
    max_radii = np.maximum.reduceat(radii[nodes], starts)
    variation = np.abs(radii[nodes] - radii[nxt])
    angular = np.add.reduceat(d[nodes, nxt] - variation, starts) + d[0, nodes[starts]] - radii[nodes[starts]]
    loads = np.add.reduceat(weights[nodes], starts)
    owner = np.empty(len(weights), dtype=np.int64)
    owner[0] = -1
    owner[nodes] = np.repeat(np.arange(len(routes)), sizes)
    route = owner[1:]
    position = np.empty(len(weights), dtype=np.int64)
    position[nodes] = np.arange(len(nodes)) - starts[owner[nodes]]
    columns = np.empty((10, len(nodes)), dtype=np.float64)
    columns[0] = radii[1:]
    columns[1, nodes - 1] = d[prev, nodes] + d[nodes, nxt] - d[prev, nxt]
    columns[2] = (np.maximum(0.0, lengths - 2.0 * max_radii) / (sizes + 1))[route]
    columns[3] = (np.maximum(0.0, angular) / (sizes + 1))[route]
    columns[4] = 0.5 * layers.shell_excess(outer)[route]
    columns[5] = 1.0 - loads[route]
    fleet = target if target is not None else len(routes)
    columns[6] = len(nodes) / fleet
    columns[7] = weights.sum() / fleet
    columns[8] = fraction
    columns[9] = stagnation
    return SimpleNamespace(owner=owner, position=position, columns=columns)


def _expired(deadline):
    return deadline is not None and time.perf_counter() >= deadline


def _recreate(routes, removed, dirty, d, weights, radii, target, penalty, hook, deadline):
    q = len(removed)
    slots = len(routes) + q + 1
    pending = np.asarray(removed, dtype=np.int64)
    alive = np.ones(q, dtype=np.bool_)
    deltas = np.empty((q, slots))
    positions = np.empty((q, slots), dtype=np.int64)
    loads, outer = np.zeros(slots), np.zeros(slots)
    features = np.empty((4 * q, 9))
    customers, destinations = np.empty(4 * q, dtype=np.int64), np.empty(4 * q, dtype=np.int64)
    singleton = 2.0 * d[0, pending]

    for dst, route in enumerate(routes):
        seq = np.asarray(route, dtype=np.int64)
        loads[dst], outer[dst] = weights[seq].sum(), radii[seq].max()
        kernels.refresh_insertions(d, weights, pending, alive, seq, loads[dst], dst,
                                   kernels.MAX_LOAD, deltas, positions)
    for step in range(q):
        if _expired(deadline):
            return False
        count = len(routes)
        n_actions = kernels.insertion_actions(deltas, alive, pending, singleton, loads, outer,
                                              weights, radii, count, target or 0, penalty,
                                              features, customers, destinations)
        features_view = features[:n_actions]
        scores = _hook_scores(hook, features_view.T)
        # Penalize incremental overload in the same normalized length units as delta.
        indices = customers[:n_actions]
        added = features_view[:, 6] - np.maximum(0.0, loads[destinations[:n_actions]] - 1.0)
        effective = scores - penalty * added
        selected = int(np.argmax(_stable_scores(effective)))
        if getattr(hook, "observe_insertion", None) is not None:
            hook.observe_insertion(features_view.copy(), effective.copy(), selected,
                                   pending[indices], destinations[:n_actions].copy())
        index, dst = int(indices[selected]), int(destinations[selected])
        u = int(pending[index])
        alive[index] = False
        if dst == count:
            routes.append([u])
        else:
            routes[dst] = routes[dst].copy()
            routes[dst].insert(int(positions[index, dst]), u)
        loads[dst] += weights[u]
        outer[dst] = max(outer[dst], radii[u])
        dirty.add(dst)
        if step + 1 < q:
            kernels.refresh_insertions(d, weights, pending, alive, np.asarray(routes[dst]), loads[dst],
                                       dst, kernels.MAX_LOAD, deltas, positions)
    return True


def _overload(routes, weights):
    return math.fsum(max(0.0, math.fsum(weights[u] for u in route) - 1.0) for route in routes)


def _repair(routes, d, weights, demands, capacity, target, deadline):
    """Peel overloaded routes by minimum distance delta, then restore the fleet."""
    repaired = [route.copy() for route in routes]
    loads = [math.fsum(weights[u] for u in route) for route in repaired]
    for src, route in enumerate(repaired):
        while loads[src] > 1.0 + kernels.EPS:
            if _expired(deadline):
                return None
            best = (math.inf, -1, -1, -1)
            for i, u in enumerate(route):
                removal = _remove_delta(route, i, d)
                for dst, other in enumerate(repaired):
                    if dst != src and loads[dst] + weights[u] <= 1.0 + kernels.EPS:
                        delta, pos = _best_insert(other, u, d)
                        best = min(best, (removal + delta, i, dst, pos))
            _, i, dst, pos = best
            if dst < 0:
                i = min(range(len(route)), key=lambda p: (_remove_delta(route, p, d)
                        + 2.0 * d[0, route[p]], p))
                repaired.append([])
                loads.append(0.0)
                dst, pos = len(repaired) - 1, 0
            u = route.pop(i)
            repaired[dst].insert(pos, u)
            loads[src] -= weights[u]
            loads[dst] += weights[u]
    repaired = [route for route in repaired if route]
    if target is not None and len(repaired) != target:
        if _expired(deadline):
            return None
        try:
            repaired = repair_exact_k(repaired, d, demands, capacity, target)
        except ValueError:
            return None
    return repaired


def _cost(routes, d):
    return math.fsum(_distance(route, d) for route in routes)


def run_sisr_v2(
    dmat, demands, capacity, *, program=CLASSIC_SISR_V2_PROGRAM, max_iterations=200,
    fleet_mode="free_fleet", target_k=None, seed=DEFAULT_SEED, time_budget_ms=None,
    initial_repair=None, on_initial=None,
):
    """Return a verified-by-construction feasible incumbent and search diagnostics.

    The wall-clock limit is cooperative. Constructing the first feasible
    incumbent and an in-flight compiled local-search phase can cross it.
    """
    started = time.perf_counter()
    if time_budget_ms is not None and (not math.isfinite(time_budget_ms) or time_budget_ms < 0):
        raise ValueError("invalid_time_budget_ms")
    deadline = None if time_budget_ms is None else started + time_budget_ms / 1000.0
    max_iterations = operator.index(max_iterations)
    if max_iterations < 0 or fleet_mode not in {"exact_k", "free_fleet"}:
        raise ValueError("invalid_cvrp_v2_options")
    raw = np.asarray(dmat, dtype=np.float64)
    demands = np.asarray(demands, dtype=np.float64)
    n = demands.size - 1
    if (n < 0 or demands.shape != (n + 1,) or raw.shape != (n + 1, n + 1)
            or not np.isfinite(raw).all() or np.any(raw < 0)
            or not math.isfinite(capacity) or capacity <= 0
            or not np.isfinite(demands).all() or demands[0] != 0 or np.any(demands < 0)
            or np.any(demands / capacity > 1.0 + kernels.EPS)):
        raise ValueError("invalid_cvrp_inputs")
    exact = fleet_mode == "exact_k"
    if exact and target_k is None:
        raise ValueError("exact_k_requires_target_k")
    target = operator.index(target_k) if exact else None
    if exact and not ((n == 0 and target == 0) or 1 <= target <= n):
        raise ValueError("invalid_target_k")
    stats = dict(iterations_completed=0, infeasible_iterations=0, accepted_infeasible=0,
                 local_search_excursions=0, failed_repairs=0, lambda_bar=2.0)
    if not n:
        return [], {**stats, "tour_length": 0.0, "budget_exhausted": False}

    radii = _shortest_depot_radii(raw)
    radius = float(radii.max()) or float(raw.max()) or 1.0
    d = np.ascontiguousarray(raw / radius)
    weights = np.ascontiguousarray(demands / capacity)
    if deadline is None:
        initial, _ = run_cvrp_parallel_merge_static_v1(d, weights, 1.0, _cw_priority, time_budget_ms=None)
    else:
        initial, _ = solve_cw_parallel_merge(d, weights, 1.0,
                                             time_budget_ms=max(0.0, (deadline - time.perf_counter()) * 1000))
    current = [route[1:-1] for route in initial]
    if exact and len(current) != target:
        repair = repair_exact_k if initial_repair is None else initial_repair
        current = repair(current, d, demands, capacity, target)
    if _overload(current, weights) > kernels.EPS:
        current = _repair(current, d, weights, demands, capacity, target, None)
        if current is None:
            raise ValueError("initial_exact_capacity_repair_failed")

    best, best_cost = current, _cost(current, d)
    if on_initial is not None:
        on_initial(current)
    if _expired(deadline):
        return normalize_routes(best), {**stats, "tour_length": _cost(best, raw), "budget_exhausted": True}
    neighbors, adjacent = kernels.build_neighbors(d)
    layers = _RadialLayers.build(radii / radius, demands, capacity)
    current, _ = kernels.local_search(current, d, weights, neighbors, adjacent, exact=exact)
    if all(math.fsum(weights[u] for u in r) <= 1.0 + kernels.EPS for r in current):
        best, best_cost = current, _cost(current, d)
    else:
        current = best
    current_cost, current_overload = best_cost, 0.0
    hooks = compile_program(program) if isinstance(program, str) else program
    policy = hooks.get('_policy') if isinstance(hooks, dict) else None
    if policy is not None:
        policy.initial(best_cost*radius)
    # Restrict only the repeated improvement phase. Preserve the common initial
    # descent and the ruin order independently of the selected graph.
    local_neighbors, local_adjacent = neighbors, adjacent
    k = getattr(policy, "degree", 0)
    if k and k < neighbors.shape[1]:
        local_neighbors = np.ascontiguousarray(neighbors[:, :k])
        local_adjacent = np.zeros_like(adjacent)
        nodes = np.arange(1, n + 1)[:, None]
        local_adjacent[nodes, local_neighbors[1:]] = True
        local_adjacent[local_neighbors[1:], nodes] = True
    span = getattr(policy, "span", None)
    compiled = getattr(policy, "compiled", None)
    alternative = None if exact else getattr(policy, "alternative", None)
    singleton_order = getattr(policy, "singleton_order", None)
    rng = np.random.default_rng(operator.index(seed))
    q_max = min(48, max(1, int(0.20 * n)), n - 1)
    q_min = min(q_max, max(4, int(0.06 * n)))
    lambda_bar, feasible_streak, infeasible_streak, stagnation = 2.0, 0, 0, 0
    for iteration in range(max_iterations if q_max else 0):
        if _expired(deadline):
            break
        fraction = iteration / max(1, max_iterations - 1)
        state = _route_state(current, d, weights, layers, target, fraction,
                             stagnation / max(1, max_iterations))
        if policy is not None:
            hooks = policy.choose(iteration, state.columns, best_cost*radius, stagnation)
        scores = _stable_scores(_hook_scores(hooks[_RUIN.name], state.columns))
        ranking = np.argsort(-scores, kind="stable")
        # Sample uniformly from complete score ties, including the neutral hook.
        rank = int(n * rng.random() ** 3)
        tied = ranking[scores[ranking] == scores[ranking[rank]]]
        anchor = int(tied[int(rng.integers(len(tied)))]) + 1
        if getattr(hooks[_RUIN.name], "observe_anchor", None) is not None:
            hooks[_RUIN.name].observe_anchor(state.columns.copy(), scores.copy(), rank, anchor)
        lo, hi = (q_min, q_max) if span is None else span(n, q_min, q_max, iteration, stagnation)
        q = int(rng.integers(lo, hi + 1))
        candidate, removed, dirty = _ruin(current, state, anchor, q, neighbors, d, rng)
        fork = None
        if alternative is not None and iteration in alternative.schedule and policy.generated:
            fork = ([r[:] for r in candidate], list(removed), set(dirty), lambda_bar)
        direct = singleton_order(removed, layers.radii, weights, d) if singleton_order and not exact else None
        if direct is not None:
            dirty.update(range(len(candidate),len(candidate)+len(removed)))
            candidate.extend([u] for u in direct)
        elif compiled is not None and not exact:
            if _expired(deadline):
                break
            compiled(candidate, removed, dirty, d, weights, layers.radii, lambda_bar)
        elif not _recreate(candidate, removed, dirty, d, weights, layers.radii, target,
                           lambda_bar, hooks[_RECREATE.name], deadline):
            break
        if _expired(deadline):
            break
        use_full = getattr(policy, 'full', False)
        candidate, excursions = kernels.local_search(
            candidate, d, weights, neighbors if use_full else local_neighbors, adjacent if use_full else local_adjacent, dirty=dirty,
            exact=exact and len(candidate) == target, limit=kernels.MAX_LOAD, penalty=lambda_bar,
        )
        stats["iterations_completed"] += 1
        stats["local_search_excursions"] += excursions
        cost = _cost(candidate, d)
        overload = _overload(candidate, weights)
        capacity_ok = all(math.fsum(weights[u] for u in r) <= 1.0 + kernels.EPS for r in candidate)
        fleet_ok = target is None or len(candidate) == target
        if capacity_ok:
            feasible_streak, infeasible_streak = feasible_streak + 1, 0
        else:
            infeasible_streak, feasible_streak = infeasible_streak + 1, 0
            stats["infeasible_iterations"] += 1
        if feasible_streak >= 5:
            lambda_bar, feasible_streak = max(0.125, lambda_bar / 1.25), 0
        if infeasible_streak >= 3:
            lambda_bar, infeasible_streak = min(64.0, 1.35 * lambda_bar), 0

        threshold = 0.40 * (1.0 - fraction) ** 2 + 0.015
        if fleet_ok and cost + lambda_bar * overload <= min(
                best_cost + threshold, current_cost + lambda_bar * current_overload + threshold):
            current, current_cost, current_overload = candidate, cost, overload
            stats["accepted_infeasible"] += not capacity_ok

        proposal = candidate if capacity_ok and fleet_ok else _repair(
            candidate, d, weights, demands, capacity, target, deadline,
        )
        if fork is not None:
            threshold_cost = min(best_cost, _cost(proposal, d)) if proposal is not None else best_cost
            alt = alternative.attempt(iteration,
                fork, d, weights, demands, capacity, deadline,
                neighbors if use_full else local_neighbors, adjacent if use_full else local_adjacent,
                threshold_cost)
            if alt is not None:
                proposal = alt
        stagnation += 1
        if proposal is None:
            stats["failed_repairs"] += 1
            continue
        proposal_cost = cost if proposal is candidate else _cost(proposal, d)
        if (proposal_cost < best_cost - kernels.EPS
                and all(math.fsum(weights[u] for u in r) <= 1.0 + kernels.EPS for r in proposal)
                and (target is None or len(proposal) == target)):
            best, best_cost = proposal, proposal_cost
            if policy is not None:
                policy.update(iteration, best_cost*radius, best)
            if current_cost + lambda_bar * current_overload > best_cost + threshold:
                current, current_cost, current_overload = best, best_cost, 0.0
            stagnation = 0
    return normalize_routes(best), {**stats, "lambda_bar": lambda_bar, "tour_length": _cost(best, raw),
                                    "budget_exhausted": _expired(deadline)}


def solve_sisr_v2(dmat, demands, capacity, **options):
    """Solve CVRP using the v2 dual-hook search."""
    return run_sisr_v2(dmat, demands, capacity, **options)[0]


def load_generated_suite(suite_id: str, *, allow_final_test: bool = False):
    """Build a deterministic, split-specific suite without writing benchmark files."""
    hard = suite_id == HARD_LARGE_SUITE
    if hard and allow_final_test is not True:
        raise PermissionError("hard_large_suite_locked")
    if suite_id not in GENERATED_SUITES:
        raise ValueError(f"unknown_cvrp_v2_generated_suite:{suite_id}")
    count, low, high, seed, split, role = {
        DEV_SUITE: (30, 40, 350, 202612091, "dev_train", "diagnostic_interactive"),
        SELECT_SUITE: (36, 40, 400, 202612092, "selection", "selection_tuning"),
        HARD_LARGE_SUITE: (60, 200, 600, 202612093, "heldout", "final_acceptance"),
    }[suite_id]
    instances = []
    for i, (n, child_seed) in enumerate(zip(np.rint(np.linspace(low, high, count)).astype(int),
                                            np.random.SeedSequence(seed).spawn(count))):
        rng = np.random.Generator(np.random.PCG64(child_seed))
        style = "clustered_eccentric_tight" if hard else (
            "uniform", "clustered", "eccentric", "tight_capacity",
        )[i % 4]
        clustered = hard or style in {"clustered", "tight_capacity"}
        eccentric = hard or style == "eccentric"
        tight = hard or style == "tight_capacity"
        if clustered:
            centers = rng.uniform(12, 88, size=(int(rng.integers(4, 9)), 2))
            order = np.resize(rng.permutation(len(centers)), n)
            rng.shuffle(order)
            points = np.clip(centers[order] + rng.normal(0, rng.uniform(2, 6), size=(n, 2)), 0, 100)
        else:
            points = rng.uniform(0, 100, size=(n, 2))
        depot = [-25.0, float(rng.uniform(-15, 15))] if eccentric else [50.0, 50.0]
        fleet = max(2, math.ceil(n / int(rng.integers(9, 24))))
        capacity = 100
        weights = np.empty(n, dtype=int)
        load = int(rng.integers(85, 97) if tight else rng.integers(65, 85))
        for group in np.array_split(rng.permutation(n), fleet):
            probabilities = rng.dirichlet(np.full(len(group), 4.0))
            weights[group] = 1 + rng.multinomial(load - len(group), probabilities)
        instances.append({
            "instance_id": f"{suite_id}_{i + 1:02d}", "size": int(n), "spatial": style,
            "depot_style": "eccentric" if eccentric else "centre", "depot": depot,
            "customer_coordinates": np.round(points, 8).tolist(), "demands": weights.tolist(),
            "capacity": capacity, "k_vehicles": fleet, "fleet_rho_q": load / capacity,
            "reference_kind": None, "reference_objective": None,
        })
    content = json.dumps(instances, sort_keys=True, separators=(",", ":"))
    return {
        "suite_id": suite_id, "split": split, "role": role, "distance_convention": "euc_2d_float",
        "fleet_mode": "free_fleet", "data_manifest_hash": hashlib.sha256(content.encode()).hexdigest(),
        "reference_manifest_hash": None, "instances": instances,
    }
