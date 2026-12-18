"""Separate structure, scoring source, activation schedule, and conditional finish."""
from time import perf_counter as now
import numpy as np
from paired.guided import adapters as a, _alpha, _configured, matrix
from agent_skill_loop.bilevel_v3.solver_spaces import champion_config, SolverConfig, neutral_probe_program


class Control:
    def __init__(self, task, cfg, plan, *, start=None, deadline=None):
        self.task = task
        self.cfg = cfg
        self.schedule = plan.get('use', 'always')
        self.progress = plan.get('progress')
        self.start = start
        self.deadline = deadline
        self.base = a.compile_configured_program(task, cfg, neutral_probe_program(task, cfg))
        self.gen = a.compile_configured_program(task, cfg, plan['program'])
        self.count = self.calls = 0

    def _align_progress(self, x):
        if self.progress != 'time' or self.start is None or self.deadline is None:
            return x
        span = max(1e-6, self.deadline - self.start)
        frac = min(1.0, max(0.0, (now() - self.start) / span))
        if self.task == 'tsp' and len(x) >= 7:
            aligned = list(x)
            aligned[6] = np.full_like(x[6], frac)
            return tuple(aligned)
        return x

    def active(self, i, gap):
        use = self.schedule == 'always' or i < 6 or (self.schedule == 'revisit' and gap >= 20 and gap % 20 < 4)
        self.count += use
        self.calls += 1
        return self.gen if use else self.base

    def choose(self, i, features, best, gap):
        return self.active(i, gap)

    def initial(self, *args):
        pass

    def update(self, *args):
        pass

    def score(self, *x):
        aligned = self._align_progress(x)
        # TSP supplies stagnation clipped at eight, use the first plateau only per eight visits.
        if self.schedule == 'revisit':
            use = self.calls < 6 or (aligned[7][0] >= 1 and self.calls % 8 == 0)
            self.count += use
            self.calls += 1
            return (self.gen if use else self.base)(*aligned)
        return self.active(self.calls, 0)(*aligned)


def solve(task, plan, case, seed, rounds):
    cfg = SolverConfig.from_dict(plan['solver_config'])
    xy, w, q, b = case
    t = now()
    deadline = t + (.94 * b if rounds is None else 600.)
    ctl = Control(task, cfg, plan, start=t, deadline=deadline if rounds is None else None)
    d = matrix(xy)
    if task == 'cvrp':
        sol, info = a.run_cvrp_configured(
            d, np.asarray(w, float), float(q), config=cfg,
            program={'_policy': ctl}, max_iterations=rounds or 1000, seed=seed,
            time_budget_ms=1000 * max(0., deadline - now()),
        )
    else:
        opts = dict(hook=ctl.score, template_options=dict(seed=seed, max_iterations=rounds or 1000),
                    time_budget_ms=deadline * 1000)
        if cfg == champion_config(task):
            sol, info = _alpha(d, **opts)
        else:
            sol, info = _configured(d, config=cfg, **opts)
    return dict(solution=sol, elapsed=now() - t, rounds=int(info['iterations_completed']),
                active=ctl.count, calls=ctl.calls)


def evaluate(task, plan, cases, seed=141, rounds=None):
    if 'vehicle' in plan:
        from .vehicle import evaluate as run
        return run(plan['vehicle'], cases, seed, rounds)
    rng = np.random.default_rng(94)
    warm = (rng.integers(0, 10001, (60, 2)).tolist(), [0] + [1] * 59 if task == 'cvrp' else None, 9, 1.)
    solve(task, plan, warm, seed, 2)
    return [solve(task, plan, c, seed, rounds) for c in cases]