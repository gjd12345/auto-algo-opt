"""Paired benchmark adapter for the V3 solver family. No model/API access."""
import inspect
from time import perf_counter

import numpy as np

from agent_skill_loop.bilevel_v3 import task_adapters as adapters
from agent_skill_loop.bilevel_v3.solver_spaces import champion_config, neutral_probe_program
from finalbench.pilot import matrix


def _timed_tsp(function):
    """Add one wall-clock check per GLS round in an isolated function namespace.

    Both upstream TSP routines accept but ignore time_budget_ms. Here that
    argument carries an absolute perf_counter deadline in milliseconds.
    The requested iteration budget remains the original feature denominator.
    """
    source = inspect.getsource(function)
    loop = "    for iteration in range(iterations):"
    if source.count(loop) != 1:
        raise RuntimeError("TSP template loop changed")
    source = source.replace(loop, loop + """
        if _clock() >= time_budget_ms / 1000:
            iterations = iteration
            break""")
    namespace = dict(function.__globals__, _clock=perf_counter)
    exec(source, namespace)
    return namespace[function.__name__]


# Dispatch explicitly so the champion cannot bypass the deadline by delegation.
_alpha = _timed_tsp(adapters.tsp.tsp_v2_alpha_gls)
_configured = _timed_tsp(adapters.run_tsp_configured)


def _run(task, config, hook, case, seed, rounds):
    xy, w, q, seconds = case
    start = perf_counter()
    deadline = start + 0.94 * seconds
    d = matrix(xy)
    if task == "cvrp":
        demands = np.asarray(w, np.float64)
        sol, info = adapters.run_cvrp_configured(
            d, demands, float(q), config=config, program=hook, seed=seed,
            max_iterations=rounds, fleet_mode="free_fleet",
            time_budget_ms=1000 * max(0.0, deadline - perf_counter()),
        )
    else:
        options = dict(hook=hook, time_budget_ms=1000 * deadline,
                       template_options=dict(seed=seed, max_iterations=rounds))
        if config == champion_config("tsp"):
            sol, info = _alpha(d, **options)
        else:
            sol, info = _configured(d, config=config, **options)
    elapsed = perf_counter() - start
    return dict(solution=sol, elapsed=elapsed, rounds=int(info["iterations_completed"]))


def evaluate(task, config, program, cases, seed):
    """Compile once, warm the selected solver, then retain every case outcome."""
    cases = list(cases)
    try:
        if task not in {"cvrp", "tsp"}:
            raise ValueError("unsupported task")
        if config is None and program is None:
            config = champion_config(task)
            program = neutral_probe_program(task, config)
        hook = adapters.compile_configured_program(task, config, program)
        rng = np.random.default_rng(141)
        xy = rng.integers(0, 1001, (40, 2)).tolist()
        w = [0] + rng.integers(1, 11, 39).tolist() if task == "cvrp" else None
        _run(task, config, hook, (xy, w, 50, 120), seed, 2)
    except Exception as exc:
        return [dict(solution=None, elapsed=0.0, error=f"warmup {type(exc).__name__}: {str(exc)[:240]}")
                for _ in cases]
    results = []
    for case in cases:
        start = perf_counter()
        try:
            results.append(_run(task, config, hook, case, seed, 1000))
        except Exception as exc:
            results.append(dict(solution=None, elapsed=perf_counter() - start,
                                error=f"{type(exc).__name__}: {str(exc)[:240]}"))
    return results
