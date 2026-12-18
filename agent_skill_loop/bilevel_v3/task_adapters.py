"""Configured solvers and numeric development-suite measurements."""

from __future__ import annotations

import hashlib
import json
import math
import operator
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import numpy as np
from numba import njit

from agent_skill_loop.cvrp_workbench.protocol import (
    normalize_routes, prepare_instance_arrays, verify_cvrp_solution,
)
from agent_skill_loop.cvrp_workbench.tsp_obp import compute_tsp_distance_matrix, verify_tsp_solution
from agent_skill_loop.interface_design import cvrp_sisr_v2 as cvrp
from agent_skill_loop.interface_design import obp_v2 as obp
from agent_skill_loop.interface_design import tsp_v2 as tsp
from agent_skill_loop.interface_design.runtime import compile_hook_function

from .solver_spaces import SolverConfig, champion_config, normalize_problem_family


def _require_family(task, config):
    family = normalize_problem_family(task)
    if not isinstance(config, SolverConfig) or config.problem_family != family:
        raise ValueError("solver_config_problem_family_mismatch")
    return family


def hook_signatures(task):
    """Return the frozen vector-hook names and positional argument names."""
    family = normalize_problem_family(task)
    if family == "cvrp":
        return {spec.name: spec.signature for spec in (cvrp._RUIN, cvrp._RECREATE)}
    if family == "tsp":
        return {tsp._HOOK_NAME: tsp.ALPHA_FEATURES}
    return {"score_bins": obp.HOOK_ARGS}


def _obp_space(config):
    slots = config.slots
    if slots["guard_mode"] == "none":
        return slots["action_space"]
    return obp.GUARDED_ANYFIT if slots["action_space"] == obp.ANYFIT else obp.GUARDED_OPEN_AWARE


@lru_cache(maxsize=128)
def _compile_tsp(program):
    return compile_hook_function(program, hook_name=tsp._HOOK_NAME, expected_args=tsp.ALPHA_FEATURES)


@lru_cache(maxsize=128)
def _compile_obp(program, action_space):
    return obp.compile_obp_v2_program(program, action_space=action_space)


def compile_configured_program(task, config, program):
    """Compile the supplied source through the corresponding V2 hook gate."""
    family = _require_family(task, config)
    if family == "cvrp":
        return cvrp.compile_program(program)
    if family == "tsp":
        return _compile_tsp(program)
    return _compile_obp(program, _obp_space(config))


def _radial_ruin(routes, anchor, count, radii, rng):
    nodes = np.arange(1, len(radii), dtype=np.int64)
    eligible = nodes[nodes != anchor]
    weights = 1.0 + radii[eligible]
    sampled = rng.choice(eligible, count - 1, replace=False, p=weights / weights.sum())
    removed = {anchor, *sampled.tolist()}
    remaining, dirty = [], set()
    for route in routes:
        kept = [node for node in route if node not in removed]
        if kept:
            if len(kept) != len(route):
                dirty.add(len(remaining))
            remaining.append(kept)
    return remaining, sorted(removed), dirty


def _recreate(routes, removed, dirty, distances, weights, radii, target,
              penalty, hook, deadline, *, strict, greedy):
    if not strict and not greedy:
        return cvrp._recreate(
            routes, removed, dirty, distances, weights, radii, target, penalty, hook, deadline,
        )
    kernels = cvrp.kernels
    q = len(removed)
    n_slots = len(routes) + q + 1
    pending = np.asarray(removed, dtype=np.int64)
    alive = np.ones(q, dtype=np.bool_)
    deltas = np.empty((q, n_slots))
    positions = np.empty((q, n_slots), dtype=np.int64)
    loads, outer = np.zeros(n_slots), np.zeros(n_slots)
    features = np.empty((4 * q, len(cvrp._RECREATE.signature)))
    customers, destinations = np.empty(4 * q, dtype=np.int64), np.empty(4 * q, dtype=np.int64)
    singleton = 2.0 * distances[0, pending]
    limit = 1.0 if strict else kernels.MAX_LOAD

    def refresh(dst):
        kernels.refresh_insertions(
            distances, weights, pending, alive, np.asarray(routes[dst], dtype=np.int64),
            loads[dst], dst, limit, deltas, positions,
        )

    for dst, route in enumerate(routes):
        loads[dst], outer[dst] = weights[route].sum(), radii[route].max()
        refresh(dst)
    for step in range(q):
        if cvrp._expired(deadline):
            return False
        count = len(routes)
        n_actions = kernels.insertion_actions(
            deltas, alive, pending, singleton, loads, outer, weights, radii, count,
            target or 0, penalty, features, customers, destinations,
        )
        chosen = []
        seen = set()
        for action in range(n_actions):
            index, dst = int(customers[action]), int(destinations[action])
            if dst == count:
                # V2 can create a temporary extra route when no insertion fits.
                if (strict or greedy) and target is not None and count >= target:
                    continue
            elif greedy:
                # V2 emits existing destinations in rank order for each customer.
                if index in seen:
                    continue
                seen.add(index)
            chosen.append(action)
        if not chosen:
            return False
        columns = features[chosen]
        if greedy:
            columns[:, 1] = 0.0
        indices, destinations_view = customers[chosen], destinations[chosen]
        scores = cvrp._hook_scores(hook, columns.T)
        added = columns[:, 6] - np.maximum(0.0, loads[destinations_view] - 1.0)
        effective = scores - penalty * added
        selected = int(np.argmax(cvrp._stable_scores(effective)))
        if getattr(hook, "observe_insertion", None) is not None:
            hook.observe_insertion(columns.copy(), effective.copy(), selected,
                                   pending[indices], destinations_view.copy())
        index, dst = int(indices[selected]), int(destinations_view[selected])
        node = int(pending[index])
        alive[index] = False
        if dst == count:
            routes.append([node])
        else:
            routes[dst] = routes[dst].copy()
            routes[dst].insert(int(positions[index, dst]), node)
        loads[dst] += weights[node]
        outer[dst] = max(outer[dst], radii[node])
        dirty.add(dst)
        if step + 1 < q:
            refresh(dst)
    return True


def _cvrp_feasible(routes, weights, target):
    return ((target is None or len(routes) == target)
            and all(math.fsum(weights[u] for u in route) <= 1.0 + cvrp.kernels.EPS for route in routes))


@njit(nogil=True)
def _intra_two_opt(route, distances, tolerance):
    size = len(route)
    while True:
        best, left, right = 0.0, -1, -1
        for i in range(size - 1):
            before = route[i - 1] if i else 0
            first = route[i]
            reversed_delta = 0.0
            for j in range(i + 1, size):
                previous, last = route[j - 1], route[j]
                after = route[j + 1] if j + 1 < size else 0
                reversed_delta += distances[last, previous] - distances[previous, last]
                delta = (reversed_delta + distances[before, last] + distances[first, after]
                         - distances[before, first] - distances[last, after])
                if delta < best - tolerance:
                    best, left, right = delta, i, j
        if left < 0:
            return
        while left < right:
            route[left], route[right] = route[right], route[left]
            left += 1
            right -= 1


def run_cvrp_configured(
    dmat, demands, capacity, *, config, program=cvrp.CLASSIC_SISR_V2_PROGRAM,
    max_iterations=200, fleet_mode="free_fleet", target_k=None, seed=cvrp.DEFAULT_SEED,
    time_budget_ms=None,
):
    """Run a configured CVRP engine with a verified feasible incumbent."""
    _require_family("cvrp", config)
    if config == champion_config("cvrp"):
        # Direct delegation also preserves every random draw and tie break.
        return cvrp.run_sisr_v2(
            dmat, demands, capacity, program=program, max_iterations=max_iterations,
            fleet_mode=fleet_mode, target_k=target_k, seed=seed, time_budget_ms=time_budget_ms,
        )

    started = time.perf_counter()
    kernels = cvrp.kernels
    slots = config.slots
    strict = slots["infeasible_excursion"] == "strict_feasible"
    greedy = slots["recreate"] == "greedy_best_insert"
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
    penalty = 0.0 if strict else 2.0
    stats = dict(iterations_completed=0, infeasible_iterations=0, accepted_infeasible=0,
                 local_search_excursions=0, failed_repairs=0, lambda_bar=penalty)
    if not n:
        return [], {**stats, "tour_length": 0.0, "budget_exhausted": False}

    radii = cvrp._shortest_depot_radii(raw)
    radius = float(radii.max()) or float(raw.max()) or 1.0
    distances = np.ascontiguousarray(raw / radius)
    weights = np.ascontiguousarray(demands / capacity)
    if deadline is None:
        initial, _ = cvrp.run_cvrp_parallel_merge_static_v1(
            distances, weights, 1.0, cvrp._cw_priority, time_budget_ms=None,
        )
    else:
        initial, _ = cvrp.solve_cw_parallel_merge(
            distances, weights, 1.0, time_budget_ms=max(0.0, (deadline - time.perf_counter()) * 1000),
        )
    current = [route[1:-1] for route in initial]
    if exact and len(current) != target:
        current = cvrp.repair_exact_k(current, distances, demands, capacity, target)
    if not _cvrp_feasible(current, weights, target):
        current = cvrp._repair(current, distances, weights, demands, capacity, target, None)
        if current is None or not _cvrp_feasible(current, weights, target):
            raise ValueError("initial_exact_capacity_repair_failed")

    best = current

    def finish():
        return normalize_routes(best), {**stats, "lambda_bar": penalty,
                                        "tour_length": cvrp._cost(best, raw),
                                        "budget_exhausted": cvrp._expired(deadline)}

    if cvrp._expired(deadline):
        return finish()
    neighbors, adjacent = kernels.build_neighbors(distances)

    def descend(routes, *, dirty=None, load_limit=1.0, price=0.0):
        if slots["local_search"] == "full_cross_route":
            return kernels.local_search(
                routes, distances, weights, neighbors, adjacent, dirty=dirty,
                exact=exact and len(routes) == target, limit=load_limit, penalty=price,
            )
        result = routes.copy()
        for i in range(len(routes)):
            if dirty is None or i in dirty:
                nodes = np.asarray(routes[i], dtype=np.int32)
                _intra_two_opt(nodes, distances, kernels.EPS)
                result[i] = nodes.tolist()
        return result, 0

    polished, _ = descend(current)
    if _cvrp_feasible(polished, weights, target):
        current = best = polished
    if slots["destroy"] == "none":
        return finish()

    best_cost = current_cost = cvrp._cost(best, distances)
    current_overload = 0.0
    hooks = cvrp.compile_program(program) if isinstance(program, str) else program
    layers = cvrp._RadialLayers.build(radii / radius, demands, capacity)
    policy = hooks.get('_policy') if isinstance(hooks, dict) else None
    if policy is not None:
        policy.initial(best_cost*radius)
    rng = np.random.default_rng(operator.index(seed))
    q_max = min(48, max(1, int(0.20 * n)), n - 1)
    q_min = min(q_max, max(4, int(0.06 * n)))
    feasible_streak = infeasible_streak = stagnation = 0
    for iteration in range(max_iterations if q_max else 0):
        if cvrp._expired(deadline):
            break
        fraction = iteration / max(1, max_iterations - 1)
        state = cvrp._route_state(
            current, distances, weights, layers, target, fraction, stagnation / max(1, max_iterations),
        )
        if policy is not None:
            hooks = policy.choose(iteration, state.columns, best_cost*radius, stagnation)
        scores = cvrp._stable_scores(cvrp._hook_scores(hooks[cvrp._RUIN.name], state.columns))
        ranking = np.argsort(-scores, kind="stable")
        rank = int(n * rng.random() ** 3)
        tied = ranking[scores[ranking] == scores[ranking[rank]]]
        anchor = int(tied[int(rng.integers(len(tied)))]) + 1
        if getattr(hooks[cvrp._RUIN.name], "observe_anchor", None) is not None:
            hooks[cvrp._RUIN.name].observe_anchor(state.columns.copy(), scores.copy(), rank, anchor)
        q = int(rng.integers(q_min, q_max + 1))
        if slots["destroy"] == "string_sisr":
            candidate, removed, dirty = cvrp._ruin(current, state, anchor, q, neighbors, distances, rng)
        else:
            candidate, removed, dirty = _radial_ruin(current, anchor, q, layers.radii, rng)
        completed = _recreate(
            candidate, removed, dirty, distances, weights, layers.radii, target, penalty,
            hooks[cvrp._RECREATE.name], deadline, strict=strict, greedy=greedy,
        )
        if cvrp._expired(deadline):
            break
        stats["iterations_completed"] += 1
        stagnation += 1
        if not completed:
            stats["failed_repairs"] += 1
            continue
        candidate, excursions = descend(
            candidate, dirty=dirty, load_limit=1.0 if strict else kernels.MAX_LOAD, price=penalty,
        )
        stats["local_search_excursions"] += excursions
        cost = cvrp._cost(candidate, distances)
        overload = cvrp._overload(candidate, weights)
        capacity_ok = _cvrp_feasible(candidate, weights, None)
        fleet_ok = target is None or len(candidate) == target
        stats["infeasible_iterations"] += not capacity_ok
        if not strict:
            feasible_streak, infeasible_streak = (
                (feasible_streak + 1, 0) if capacity_ok else (0, infeasible_streak + 1)
            )
            if feasible_streak >= 5:
                penalty, feasible_streak = max(0.125, penalty / 1.25), 0
            if infeasible_streak >= 3:
                penalty, infeasible_streak = min(64.0, 1.35 * penalty), 0
        elif not (capacity_ok and fleet_ok):
            stats["failed_repairs"] += 1
            continue
        threshold = 0.40 * (1.0 - fraction) ** 2 + 0.015
        if fleet_ok and cost + penalty * overload <= min(
                best_cost + threshold, current_cost + penalty * current_overload + threshold):
            current, current_cost, current_overload = candidate, cost, overload
            stats["accepted_infeasible"] += not capacity_ok
        proposal = candidate if capacity_ok and fleet_ok else cvrp._repair(
            candidate, distances, weights, demands, capacity, target, deadline,
        )
        if proposal is None:
            stats["failed_repairs"] += 1
            continue
        proposal_cost = cost if proposal is candidate else cvrp._cost(proposal, distances)
        if proposal_cost < best_cost - kernels.EPS and _cvrp_feasible(proposal, weights, target):
            best, best_cost = proposal, proposal_cost
            if policy is not None:
                policy.update(iteration, best_cost*radius, best)
            if current_cost + penalty * current_overload > best_cost + threshold:
                current, current_cost, current_overload = best, best_cost, 0.0
            stagnation = 0
    return finish()


def run_tsp_configured(
    dmat, hook=None, *, config, program=None, postprocess_mode="none",
    time_budget_ms=None, template_options=None, capture_merge_sequence=False,
):
    """Run configured candidate-graph and local-search stages around frozen GLS kernels."""
    _require_family("tsp", config)
    if program is not None:
        if hook is not None:
            raise ValueError("specify_one_tsp_hook")
        hook = _compile_tsp(program)
    if config == champion_config("tsp"):
        return tsp.tsp_v2_alpha_gls(
            dmat, hook, postprocess_mode=postprocess_mode, time_budget_ms=time_budget_ms,
            template_options=template_options, capture_merge_sequence=capture_merge_sequence,
        )
    kernels = tsp.kernels
    slots = config.slots
    iterations, seed = tsp._budget(template_options, postprocess_mode)
    matrix = tsp._distance_matrix(dmat)
    n = len(matrix)
    scale = float(matrix.max())
    tol = scale * 1e-12
    hook = tsp._classic_alpha_score if hook is None else hook
    initial = kernels.nearest_tour(matrix, matrix)
    graph = None
    if slots["candidate_graph"] == "alpha_1tree":
        graph = kernels.compute_held_karp_alpha_graph(matrix, tsp._K_ALPHA)
        neighbors = graph.neighbors
        sigma = tsp._normalization_scale(matrix, graph.lower_bound)
        alpha_tour = kernels.nearest_tour(matrix, graph.alpha)
        if kernels.tour_cost(matrix, alpha_tour) < kernels.tour_cost(matrix, initial):
            initial = alpha_tour
    else:
        neighbors = kernels.geometric_candidates(matrix, k=20)
        sigma = 1.0
    three_opt = slots["local_search"] == "two_three_or_opt"
    or_opt = slots["local_search"] != "two_opt_only"
    present = kernels.candidate_mask(neighbors) if three_opt else None
    penalties = np.zeros(matrix.shape, dtype=np.int32)
    plain_penalties = np.zeros((1, 1), dtype=np.int32)
    rng = np.random.default_rng(seed)

    def descend(tour, *, penalized=False):
        return kernels.local_search(
            tour, matrix, neighbors, penalties if penalized else plain_penalties,
            tsp._GLS_WEIGHT * sigma if penalized else 0.0, tol, present,
            use_or_opt=or_opt, use_three_opt=three_opt and not penalized,
        )

    current = best = descend(initial)
    best_cost = kernels.tour_cost(matrix, best)
    zero, one = np.zeros(n), np.ones(n)
    if graph is None:
        sigma = best_cost / n or scale or 1.0
    stagnation = informative = kicks = 0
    actions = [] if capture_merge_sequence else None
    for iteration in range(iterations):
        right = np.roll(current, -1)
        counts = penalties[current, right]
        if graph is None:
            alpha, rank_u, rank_v, gap = zero, one, one, zero
        else:
            alpha = graph.alpha[current, right] / sigma
            rank_u = graph.ranks[current, right] / (tsp._K_ALPHA + 1)
            rank_v = graph.ranks[right, current] / (tsp._K_ALPHA + 1)
            gap = np.full(n, max(0.0, best_cost - graph.lower_bound) / sigma)
        features = (
            matrix[current, right] / sigma, alpha, rank_u, rank_v, gap, counts / (1.0 + counts),
            np.full(n, iteration / max(1, iterations - 1)),
            np.full(n, min(stagnation / tsp._STAGNATION_LIMIT, 1.0)),
        )
        action, signal = tsp._penalize(hook, features, current, right, penalties)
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
            if (slots["perturbation"] == "gls_double_bridge" and n >= 8
                    and stagnation % tsp._STAGNATION_LIMIT == 0):
                cuts = (rng.integers(n) + np.arange(4) * (n // 4)) % n
                current = descend(tsp.double_bridge_kick(best, cuts, use_numba=False))
                penalties //= 2
                kicks += 1
                cost = kernels.tour_cost(matrix, current)
                if cost < best_cost - tol:
                    best, best_cost = current, cost
                    stagnation = 0
    diagnostics = {}
    if graph is not None:
        diagnostics = {
            "L_1T": graph.lower_bound,
            "ascent_step_budget": graph.ascent_steps,
            "dual_gap_norm": max(0.0, best_cost - graph.lower_bound) / sigma,
            "sum_alpha_norm": float(graph.alpha[best, np.roll(best, -1)].sum() / sigma),
        }
    return tsp._result(best, best_cost, iterations, informative, kicks, diagnostics, initial, actions)


def run_obp_configured(
    items, capacity, score_bins=None, *, config, program=None, **options,
):
    """Configure the frozen online runner without inspecting future arrivals."""
    _require_family("online_bin_packing", config)
    action_space = _obp_space(config)
    if program is not None:
        if score_bins is not None:
            raise ValueError("specify_one_obp_hook")
        score_bins = _compile_obp(program, action_space)
    if score_bins is None:
        score_bins = obp.CLASSIC_BEST_FIT_V2
    if config.slots["feature_profile"] == "residual_only" and all(
            score_bins is not baseline for baseline in (
                obp.CLASSIC_BEST_FIT_V2, obp.CLASSIC_FIRST_FIT_V2, obp.CLASSIC_HARMONIC_ONLINE_PROGRAM,
            )):
        original = score_bins

        def score_bins(*features):
            # A bytes-backed view prevents hooks from restoring the write flag.
            zero = np.frombuffer(bytes(len(features[0]) * np.dtype(np.float64).itemsize), dtype=np.float64)
            zero.setflags(write=False)
            return original(*features[:3], *((zero,) * 10), features[13])

    if config.slots["guard_mode"] == "relaxed_guard":
        b0, eps = 2, 0.01
    else:
        b0, eps = 1, 0.005
    return obp.run_obp_v2(items, capacity, score_bins, action_space=action_space, b0=b0, eps=eps, **options)


def _dev_cases(dev_suite):
    if isinstance(dev_suite, Mapping):
        if dev_suite.get("split", "dev") not in {"dev", "dev_train"}:
            raise ValueError("expected_development_split")
        if dev_suite.get("role", "diagnostic_interactive") != "diagnostic_interactive":
            raise ValueError("expected_development_role")
        cases = dev_suite["instances"]
    else:
        cases = dev_suite
    if not isinstance(cases, Sequence) or not cases:
        raise ValueError("expected_nonempty_development_suite")
    return cases


def _quantiles(values):
    return np.quantile(values, (0.0, 0.25, 0.5, 0.75, 1.0)).tolist() if len(values) else []


def compute_dev_profile(task, dev_suite):
    """Summarize numeric distributions without suite, regime, or instance identifiers."""
    family = normalize_problem_family(task)
    cases = _dev_cases(dev_suite)
    sizes, capacities, weights, radii = [], [], [], []
    for case in cases:
        if family == "cvrp":
            points = np.asarray(case["customer_coordinates"], dtype=float)
            depot = np.asarray(case["depot"], dtype=float)
            radii.extend(np.linalg.norm(points - depot, axis=1))
            capacities.append(case["capacity"])
            weights.extend(case["demands"])
            sizes.append(len(points))
        elif family == "tsp":
            points = np.asarray(case["coordinates"], dtype=float)
            radii.extend(np.linalg.norm(points - points.mean(axis=0), axis=1))
            sizes.append(len(points))
        else:
            capacities.append(case["capacity"])
            weights.extend(case["items"])
            sizes.append(len(case["items"]))
    profile = {"instance_count": len(sizes), "size_quantiles": _quantiles(sizes)}
    if capacities:
        profile["capacity_quantiles"] = _quantiles(capacities)
    if radii:
        profile["radius_quantiles"] = _quantiles(radii)
    if weights:
        profile["demand_quantiles" if family == "cvrp" else "item_size_quantiles"] = _quantiles(weights)
    return profile


class NonfiniteScoreError(ValueError):
    """A hook or aggregate returned a nonfinite score."""


def evaluate_dev(task, config, program, dev_suite, *, iterations=None, stream_limit=None,
                 seed=0, eval_workers=1):
    """Independently verify configured dev runs and return lower-is-better metrics."""
    family = _require_family(task, config)
    cases = _dev_cases(dev_suite)
    if stream_limit is not None:
        if family != "online_bin_packing" or stream_limit < 1:
            raise ValueError("invalid_development_stream_limit")
        cases = cases[:stream_limit]
    if eval_workers < 1:
        raise ValueError("expected_positive_eval_workers")
    options = dev_suite if isinstance(dev_suite, Mapping) else {}
    convention = options.get("distance_convention", "euc_2d_float")
    fleet_mode = options.get("fleet_mode", "free_fleet")
    hook = compile_configured_program(task, config, program)
    if family == "online_bin_packing":
        compiled = hook
        chosen_features = ("surv_after", "match_tight_after", "match_wide_after", "delta_comp_pot")
        chosen_indices = tuple(obp.HOOK_ARGS.index(name) for name in chosen_features)

        def hook(*features):
            scores = np.asarray(compiled(*features))
            if scores.dtype.kind in "iuf" and not np.isfinite(scores).all():
                raise NonfiniteScoreError("nonfinite_hook_scores")
            return scores

    def one(case):
        with np.errstate(all="ignore"):
            if family == "cvrp":
                return _evaluate_cvrp(case, hook, config, convention, fleet_mode, iterations, seed)
            if family == "tsp":
                return _evaluate_tsp(case, hook, config, convention, iterations, seed)
            chosen_sums = [0.0] * len(chosen_indices)
            decision_count = 0

            def observe_choice(*features):
                nonlocal decision_count
                scores = hook(*features)
                if scores.dtype == np.float64 and scores.shape == features[0].shape and scores.size:
                    choice = int(np.argmax(scores))
                    for i, feature_index in enumerate(chosen_indices):
                        chosen_sums[i] += float(features[feature_index][choice])
                    decision_count += 1
                return scores

            result = _evaluate_obp(case, hook, config, base_hook=observe_choice)
            return (*result, chosen_sums, decision_count)

    try:
        if eval_workers == 1:
            rows = list(map(one, cases))
        else:
            with ThreadPoolExecutor(max_workers=eval_workers) as pool:
                rows = list(pool.map(one, cases))
    except ValueError as exc:
        if ("nonfinite" in str(exc) or "non-finite" in str(exc)) and not isinstance(exc, NonfiniteScoreError):
            raise NonfiniteScoreError("nonfinite_hook_scores") from exc
        raise

    scores = [row[0] for row in rows]
    if not all(math.isfinite(score) for score in scores):
        raise NonfiniteScoreError("nonfinite_dev_score")
    packed = json.dumps([row[1] for row in rows], separators=(",", ":")).encode("utf-8")
    metrics = {
        "score": math.fsum(scores),
        "scores": scores,
        "behavioral_fingerprint": hashlib.sha256(packed).hexdigest(),
        "instance_count": len(rows),
    }
    if family == "cvrp":
        metrics.update(
            fleet_sizes=[row[2] for row in rows],
            failed_repair_rate=sum(row[3] for row in rows) / max(1, sum(row[4] for row in rows)),
        )
    elif family == "tsp":
        gaps = [row[2] for row in rows if row[2] is not None]
        metrics["cycle_rate"] = math.fsum(row[3] for row in rows) / len(rows)
        if gaps:
            metrics["mean_dual_gap_norm"] = math.fsum(gaps) / len(gaps)
    else:
        decision_count = sum(row[5] for row in rows)
        for i, name in enumerate(chosen_features):
            metrics[f"chosen_{name}_mean"] = math.fsum(row[4][i] for row in rows) / max(1, decision_count)
        paired = [score - row[2] for score, row in zip(scores, rows, strict=True)]
        groups = {}
        for case, delta in zip(cases, paired, strict=True):
            groups.setdefault(case.get("obp_regime"), []).append(delta)
        item_stds = [np.std(np.asarray(case["items"], dtype=np.float64) / case["capacity"]) for case in cases]
        median_std = np.median(item_stds)
        metrics.update(
            best_fit_score=sum(row[2] for row in rows),
            max_over_bf_deficit=max(paired),
            shift_safety_regression=max(0.0, *(sum(group) / len(group) for group in groups.values())),
            scale_invariance_violations=sum(row[3] for row in rows),
            over_opening_rate=sum(delta > 0 for delta in paired) / len(rows),
            narrow_std_delta_vs_bf=math.fsum(delta for std, delta in zip(item_stds, paired, strict=True)
                                           if std <= median_std),
            wide_std_delta_vs_bf=math.fsum(delta for std, delta in zip(item_stds, paired, strict=True)
                                         if std > median_std),
        )
    return metrics


def _evaluate_cvrp(case, hook, config, convention, fleet_mode, iterations, seed):
    arrays = prepare_instance_arrays(case, convention)
    target = case.get("k_vehicles", case.get("max_vehicles"))
    routes, meta = run_cvrp_configured(
        *arrays, config=config, program=hook, max_iterations=120 if iterations is None else iterations,
        fleet_mode=fleet_mode, target_k=target, seed=seed,
    )
    verified = verify_cvrp_solution(case, routes, distance_convention=convention)
    if not verified["valid"] or (fleet_mode == "exact_k" and len(routes) != target):
        raise ValueError("configured_cvrp_solution_invalid")
    score = verified["tour_length"]
    if not math.isclose(score, meta["tour_length"], rel_tol=1e-12, abs_tol=1e-12):
        raise ValueError("configured_cvrp_objective_mismatch")
    fingerprint = sorted(min(route, route[::-1]) for route in routes)
    return score, fingerprint, len(routes), meta["failed_repairs"], meta["iterations_completed"]


def _evaluate_tsp(case, hook, config, convention, iterations, seed):
    matrix = compute_tsp_distance_matrix(case["coordinates"], distance_convention=convention)
    tour, meta = run_tsp_configured(
        matrix, hook, config=config, capture_merge_sequence=True,
        template_options={"max_iterations": 100 if iterations is None else iterations, "seed": seed},
    )
    verified = verify_tsp_solution(case, tour, distance_convention=convention, expected_matrix=matrix)
    if not verified["valid"]:
        raise ValueError("configured_tsp_solution_invalid")
    score = verified["tour_length"]
    if not math.isclose(score, meta["best_cost"], rel_tol=1e-12, abs_tol=1e-12):
        raise ValueError("configured_tsp_objective_mismatch")
    zero = tour.index(0)
    canonical = tour[zero:] + tour[:zero]
    fingerprint = min(canonical, [0, *canonical[:0:-1]])
    actions = [tuple(sorted(edge)) for edge in meta["construction_actions"]]
    repeats = sum(a == b for a, b in zip(actions, actions[1:]))
    return score, fingerprint, meta["diagnostics"].get("dual_gap_norm"), repeats / max(1, len(actions) - 1)


def _evaluate_obp(case, hook, config, *, base_hook):
    items, capacity = case["items"], case["capacity"]
    assignments, meta = run_obp_configured(items, capacity, base_hook, config=config)
    verified = obp.verify_obp_v2(items, capacity, assignments, action_space=meta["action_space"])
    if not verified["valid"]:
        raise ValueError("configured_obp_solution_invalid")
    baseline, _ = obp.run_obp_v2(items, capacity)
    scaled, _ = run_obp_configured(
        [8 * item for item in items], 8 * capacity, hook, config=config,
    )
    return verified["bins_used"], assignments, max(baseline) + 1, assignments != scaled


def build_stagnation_diagnostics(task, history, *, window=None):
    """Reduce attempt history to numeric evidence and counter-based symptoms."""
    windows = {"cvrp": 20, "tsp": 15, "online_bin_packing": 15}
    family = normalize_problem_family(task)
    window = windows[family] if window is None else operator.index(window)
    if window < 1:
        raise ValueError("expected_positive_stagnation_window")
    scores, deltas = [], []
    best = math.inf
    best_metrics = {}
    since_improvement = 0
    for row in history:
        metrics = row.get("dev_metrics") or row.get("metrics") or row
        score = metrics.get("score")
        if isinstance(score, (float, int)) and math.isfinite(score):
            scores.append(score)
            if score < best:
                if math.isfinite(best):
                    deltas.append(best - score)
                best, best_metrics, since_improvement = score, metrics, 0
                continue
            deltas.append(0.0)
        since_improvement += 1

    recent = history[-window:]
    statuses = Counter(row.get("status", "ok") for row in recent)
    denom = max(1, len(recent))
    compile_rate = statuses["compile_error"] / denom
    runtime_rate = statuses["runtime_error"] / denom
    nonfinite_rate = (statuses["nonfinite_score"] + statuses["nonfinite_error"]) / denom
    symptoms = []
    if since_improvement >= window:
        symptoms.append("stagnation")
    if nonfinite_rate:
        symptoms.append("nonfinite_score")
    if compile_rate or runtime_rate:
        symptoms.append("compile_or_runtime_error")
    if best_metrics.get("best_fit_score") is not None and best >= best_metrics["best_fit_score"]:
        symptoms.append("below_best_fit")
    thresholds = (
        ("over_opening_rate", 0.2, "over_opening"),
        ("failed_repair_rate", 0.2, "tight_capacity_lockin"),
        ("cycle_rate", 0.5, "cycle_trap"),
        ("mean_dual_gap_norm", 0.5, "high_dual_gap"),
        ("shift_safety_regression", 0.0, "distribution_shift_regression"),
        ("scale_invariance_violations", 0.0, "scale_invariance_violation"),
    )
    for key, threshold, symptom in thresholds:
        if any((row.get("dev_metrics") or row.get("metrics") or row).get(key, 0) > threshold for row in recent):
            symptoms.append(symptom)
    return {
        "recent_scores": scores[-window:],
        "recent_improvement_deltas": deltas[-window:],
        "stagnation_window_length": since_improvement,
        "compile_error_rate": compile_rate,
        "runtime_error_rate": runtime_rate,
        "nonfinite_error_rate": nonfinite_rate,
        "symptoms": symptoms,
    }
