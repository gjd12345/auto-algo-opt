"""Run the frozen paired structure–rule evaluations with local solvers."""

from __future__ import annotations

import argparse
from collections import defaultdict, deque
from datetime import date
from functools import lru_cache
import hashlib
from itertools import product
import json
import math
import multiprocessing as mp
from multiprocessing.connection import wait
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import numpy as np
from scipy.stats import wilcoxon

from agent_skill_loop.bilevel_v3 import task_adapters
from agent_skill_loop.bilevel_v3.solver_spaces import SolverConfig
from agent_skill_loop.cvrp_workbench.m31_suites import build_m31_suite
from agent_skill_loop.cvrp_workbench.protocol import prepare_instance_arrays, verify_cvrp_solution
from agent_skill_loop.cvrp_workbench.tsp_obp import compute_tsp_distance_matrix, verify_tsp_solution
from agent_skill_loop.interface_design import cvrp_sisr_v2, obp_quality, obp_v2, tsp_v2
from agent_skill_loop.path_guards import validate_output_path, validate_public_input_path
from research_agent.contracts import atomic_write_text
from tools.eval_tsp_quality import FINAL_SUITE as TSP_INDEPENDENT, load_tsp_quality_suite
from tools.verify_separability_theory import guard_output_path


WAVE1 = REPO / "experiments/unified_i1_i2/wave1"
OUT_DIR = REPO / "experiments/unified_i1_i2/wave3a"
MANIFESTS = REPO / "benchmarks/cvrp_workbench/manifests"
TASKS = ("cvrp", "tsp", "obp")
BOOTSTRAP_SEED = 20261210301
TITLE = {"cvrp": "车辆路径", "tsp": "旅行商", "obp": "在线装箱"}
CONDITION = {
    "exact_k": "固定车数", "free_fleet": "自由车数", "tsp": "",
    "m0_open": "允许主动开箱", "m0_guard": "容量预留保护",
}
FEATURES = tsp_v2.ALPHA_FEATURES
PANEL_GENERATOR_VERSION = "unified_i1_i2_panel_v1"
SEALED_CUSTODY_NOTE = (
    "New panel seeds (20261210101/102/103) post-date all prior sealed commitments; "
    "external sealed custody store was intentionally not accessed to preserve zero-blind-access isolation."
)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _packed(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def load_protocol(path=WAVE1 / "preregistration_protocol.json"):
    path = Path(path)
    frozen = json.loads((path.parent / "FREEZE_MANIFEST.json").read_text(encoding="utf-8"))
    data = path.read_bytes()
    expected = frozen[path.name]
    if len(data) != expected["bytes"] or _sha(data) != expected["sha256"]:
        raise ValueError("The preregistration protocol differs from its freeze manifest")
    return json.loads(data)


def _cvrp_panel(seed, count):
    for i, (n, child) in enumerate(zip(
        np.rint(np.linspace(40, 350, count)).astype(int),
        np.random.SeedSequence(seed).spawn(count),
        strict=True,
    )):
        rng = np.random.Generator(np.random.PCG64(child))
        regime = ("uniform", "clustered", "eccentric", "tight_capacity")[i % 4]
        if regime in {"clustered", "tight_capacity"}:
            centers = rng.uniform(12, 88, size=(int(rng.integers(4, 9)), 2))
            order = np.resize(rng.permutation(len(centers)), n)
            rng.shuffle(order)
            points = np.clip(centers[order] + rng.normal(0, rng.uniform(2, 6), size=(n, 2)), 0, 100)
        else:
            points = rng.uniform(0, 100, size=(n, 2))
        depot = [-25.0, float(rng.uniform(-15, 15))] if regime == "eccentric" else [50.0, 50.0]
        fleet = max(2, math.ceil(n / int(rng.integers(9, 24))))
        demands = np.empty(n, dtype=int)
        load = int(rng.integers(85, 97) if regime == "tight_capacity" else rng.integers(65, 85))
        for group in np.array_split(rng.permutation(n), fleet):
            probabilities = rng.dirichlet(np.full(len(group), 4.0))
            demands[group] = 1 + rng.multinomial(load - len(group), probabilities)
        yield dict(instance_id=f"unified_cvrp_{i + 1:02d}", size=int(n), spatial=regime,
                   depot_style="eccentric" if regime == "eccentric" else "centre",
                   depot=depot, customer_coordinates=np.round(points, 8).tolist(),
                   demands=demands.tolist(), capacity=100, k_vehicles=fleet, fleet_rho_q=load / 100)


def _tsp_panel(seed):
    regimes = enumerate(("uniform", "clustered", "grid"))
    for n, (regime_index, regime), rep in product((100, 200, 400), regimes, range(8)):
        rng = np.random.default_rng(np.random.SeedSequence([seed, n, regime_index, rep]))
        if regime == "uniform":
            points = rng.random((n, 2))
        elif regime == "clustered":
            centers = rng.uniform(0.15, 0.85, size=(6, 2))
            points = centers[rng.integers(len(centers), size=n)] + rng.normal(0, 0.035, size=(n, 2))
        else:
            side = math.isqrt(n - 1) + 1
            indices = rng.choice(side * side, n, replace=False)
            lattice = np.column_stack((indices % side, indices // side))
            points = (lattice + 0.5 + rng.uniform(-0.2, 0.2, size=(n, 2))) / side
        cell = f"{regime}_n{n}"
        yield dict(instance_id=f"unified_tsp_{cell}_{rep:02d}", cell=cell,
                   size=n, coordinates=points.tolist())


def _obp_panel(seed):
    cells = product(obp_v2.REGIMES, enumerate((500, 1000, 2000)),
                    enumerate((100, 150, 500, 1000)), range(2))
    for i, (regime, (size_idx, size), (cap_idx, capacity), rep) in enumerate(cells):
        rng = np.random.default_rng(np.random.SeedSequence([seed, i]))
        row = dict(instance_id=f"unified_obp_{i + 1:02d}", size=size, capacity=capacity,
                   obp_regime=regime, cell=f"{regime}_n{size}_c{capacity}")
        if regime == "weibull_multi_shape":
            shape = (1.5, 2.0, 3.0, 5.0)[(cap_idx + size_idx + rep) % 4]
            weights = rng.weibull(shape, size) * 0.43
            row.update(weibull_shape=shape, items=tuple(
                np.clip(np.rint(weights * capacity), 1, capacity).astype(np.int64).tolist()))
        else:
            row["items"] = obp_quality._stream_weights(rng, regime, size, capacity)
        yield row


def generate_panel(task, protocol=None):
    """Create exactly the new panel in the frozen enumeration order."""
    protocol = load_protocol() if protocol is None else protocol
    spec = protocol["two_by_two"]["tasks"][task]
    seed, count = spec["panel_seed"], spec["panel_count"]
    if task == "cvrp":
        panel = list(_cvrp_panel(seed, count))
    else:
        panel = list({"tsp": _tsp_panel, "obp": _obp_panel}[task](seed))
    if len(panel) != count:
        raise ValueError(f"Frozen panel count mismatch for {task}")
    return panel


def panel_fingerprint(task, case):
    """Hash input content while retaining the arrival order of online streams."""
    if task == "cvrp":
        customers = sorted((*map(float, xy), float(demand)) for xy, demand in
                           zip(case["customer_coordinates"], case["demands"], strict=True))
        content = [list(map(float, case["depot"])), float(case["capacity"]), customers]
    elif task == "tsp":
        content = sorted(tuple(map(float, xy)) for xy in case["coordinates"])
    else:
        content = [float(case["capacity"]), list(map(float, case["items"]))]
    return _sha(_packed(content))


def _generated_public_tests(task):
    if task == "cvrp":
        return cvrp_sisr_v2.load_generated_suite(cvrp_sisr_v2.HARD_LARGE_SUITE, allow_final_test=True)
    if task == "tsp":
        return load_tsp_quality_suite(TSP_INDEPENDENT, allow_final_test=True)
    return obp_quality.load_obp_stream_suite(obp_quality.INDEPENDENT_SUITE, allow_final_test=True)


def _existing_tests(task, protocol):
    paths = protocol["two_by_two"]["tasks"][task]["existing_fixed_test_manifests"]
    for relative in paths:
        path = REPO / relative
        if path.parent != MANIFESTS or not path.name.endswith("_heldout.json"):
            raise ValueError(f"Unexpected fixed public manifest: {relative}")
        manifest = json.loads(path.read_text(encoding="utf-8-sig"))
        yield path.stem.removesuffix("_heldout"), manifest
    generated = _generated_public_tests(task)
    yield generated["suite_id"], generated


def _public_comparison_panels(task, protocol):
    if task == "cvrp":
        for suite_id in (cvrp_sisr_v2.DEV_SUITE, cvrp_sisr_v2.SELECT_SUITE):
            yield suite_id, cvrp_sisr_v2.load_generated_suite(suite_id)
        for name in ("cvrp_dev_hetero_24_train", "cvrp_select_multiscale_64_selection"):
            yield name, json.loads((MANIFESTS / f"{name}.json").read_text(encoding="utf-8-sig"))
    if task in ("tsp", "obp"):
        for split in ("dev", "select"):
            suite_id = f"{task}_m31_{split}_36"
            yield suite_id, {"instances": build_m31_suite(task, split)}
    if task == "obp":
        for loader, suites in (
            (obp_v2.load_obp_v2_stream_suite, (obp_v2.DEV_SUITE, obp_v2.SELECT_SUITE)),
            (obp_quality.load_obp_stream_suite, (obp_quality.DEV_SUITE, obp_quality.SELECT_SUITE)),
        ):
            for suite_id in suites:
                yield suite_id, loader(suite_id)
    yield from _existing_tests(task, protocol)


@lru_cache(maxsize=1)
def _public_commitment_metadata():
    """Read only public metadata from the committed manifest blobs."""
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
    entries = subprocess.check_output(
        ["git", "ls-tree", "-r", "-z", head, "--", MANIFESTS.relative_to(REPO).as_posix()],
        cwd=REPO,
    ).split(b"\0")
    checks = {}
    for entry in filter(None, entries):
        header, raw_path = entry.split(b"\t", 1)
        mode, kind, blob_id = header.decode("ascii").split()
        path = os.fsdecode(raw_path)
        name = Path(path).name
        if "commitment" not in name or not name.endswith(".json"):
            continue
        if mode not in {"100644", "100755"} or kind != "blob":
            raise ValueError(f"Expected a public commitment blob: {name}")
        content = subprocess.check_output(["git", "cat-file", "blob", blob_id], cwd=REPO)
        manifest = json.loads(content)
        committed_on = subprocess.check_output(
            ["git", "log", "-1", "--format=%cs", head, "--", path], cwd=REPO, text=True,
        ).strip()
        if manifest.get("suite_role") != "final_blind_acceptance" or manifest.get("split", "blind") != "blind":
            raise ValueError(f"Unexpected role in public commitment metadata: {name}")
        checks[name] = {
            "suite_id": manifest["suite_id"], "instance_count": manifest["instance_count"],
            "commitment_status": manifest.get("commitment_status"),
            "created_at": manifest.get("created_at"), "committed_on": committed_on,
            "git_blob_id": blob_id, "content_sha256": _sha(content),
        }
    return checks


def _load_attestations(path, tasks):
    path = validate_public_input_path(path, repo=REPO)
    document = json.loads(path.read_bytes())
    if not isinstance(document, dict):
        raise ValueError("Custody attestation must be a JSON object")
    entries = document.get("attestations", [document])
    if not isinstance(entries, list) or any(
        not isinstance(entry, dict) or entry.get("task") not in tasks for entry in entries
    ):
        raise ValueError("Custody attestation tasks must match the requested panels")
    by_task = {entry["task"]: entry for entry in entries}
    if len(by_task) != len(entries) or set(by_task) != set(tasks):
        raise ValueError("Custody attestation must cover each requested panel exactly once")
    return by_task


def _validate_attestation(task, panel_digest, commitments, attestation):
    if (attestation.get("task") != task or attestation.get("panel_digest_sha256") != panel_digest
            or attestation.get("generator_version") != PANEL_GENERATOR_VERSION
            or attestation.get("disjoint") is not True):
        raise ValueError(f"Custody attestation does not affirm disjointness for the generated {task} panel")
    covered = attestation.get("commitments")
    if not isinstance(covered, dict) or covered.keys() != commitments.keys():
        raise ValueError("Custody attestation does not cover the public commitments")
    for name, public in commitments.items():
        commitment = covered[name]
        if not isinstance(commitment, dict) or any(
            field not in commitment or commitment[field] != public[field]
            for field in ("committed_on", "created_at", "git_blob_id", "content_sha256")
        ):
            raise ValueError(f"Custody attestation has stale or mismatched commitment metadata: {name}")


def check_disjointness(task, panel, protocol=None, *, custody_attestation=None):
    """Compare public input fingerprints without consulting custody data."""
    protocol = load_protocol() if protocol is None else protocol
    seed_dates = [date.fromisoformat(str(spec["panel_seed"])[:8])
                  for spec in protocol["two_by_two"]["tasks"].values()]
    commitments = _public_commitment_metadata()
    if not commitments:
        raise ValueError("No public commitments available for the panel date check")
    for name, metadata in commitments.items():
        dates = [date.fromisoformat(value[:10]) for value in
                 (metadata["committed_on"], metadata["created_at"]) if value is not None]
        if max(dates) >= min(seed_dates):
            raise ValueError(f"Public commitment metadata does not pre-date the new panel seeds: {name}")
    panel_digest = _sha(_packed(panel))
    if custody_attestation is not None:
        _validate_attestation(task, panel_digest, commitments, custody_attestation)
    keys = {panel_fingerprint(task, case) for case in panel}
    ids = {case["instance_id"] for case in panel}
    checks = {}
    for name, suite in _public_comparison_panels(task, protocol):
        cases = suite["instances"]
        other_keys = {panel_fingerprint(task, case) for case in cases}
        other_ids = {case["instance_id"] for case in cases}
        checks[name] = {"instances": len(cases), "fingerprint_matches": len(keys & other_keys),
                        "id_matches": len(ids & other_ids)}
    internal_unique = len(keys) == len(ids) == len(panel)
    return {
        "disjoint": internal_unique and all(
            not (r["fingerprint_matches"] or r["id_matches"]) for r in checks.values()
        ),
        "new_panel_unique": internal_unique, "public_panels": checks,
        "public_commitments_checked": True, "public_commitments": commitments,
        "panel_digest_sha256": panel_digest, "generator_version": PANEL_GENERATOR_VERSION,
        "public_commitments_predate_new_panel_seeds": True,
        "sealed_custody_checked": False,
        "custody_attestation_validated": custody_attestation is not None,
        "custody_mode": ("external_custody_attestation" if custody_attestation is not None
                         else "zero_blind_access_public_commitments_only"),
        "sealed_custody_note": SEALED_CUSTODY_NOTE,
    }


def holm_adjust(p_values):
    p_values = list(p_values)
    if any(not 0 <= p <= 1 for p in p_values):
        raise ValueError("Holm adjustment requires p-values in [0, 1]")
    adjusted = [0.0] * len(p_values)
    running = 0.0
    for rank, i in enumerate(sorted(range(len(p_values)), key=p_values.__getitem__)):
        running = min(1.0, max(running, (len(p_values) - rank) * p_values[i]))
        adjusted[i] = running
    return adjusted


def paired_statistics(m0h0, m0h1, m1h0, m1h1, *, strata=None,
                      bootstrap_seed=BOOTSTRAP_SEED, resamples=10000):
    """Use matched instance vectors for all effects and bootstrap draws."""
    a, b, c, d = (np.asarray(column, dtype=float) for column in (m0h0, m0h1, m1h0, m1h1))
    n = len(a)
    if any(x.shape != (n,) or not np.isfinite(x).all() for x in (a, b, c, d)):
        raise ValueError("Paired losses must be aligned finite vectors")
    if strata is not None and len(strata) != n:
        raise ValueError("Every paired instance must have one stratum")
    if resamples < 1:
        raise ValueError("The bootstrap needs at least one resample")
    natural, transfer = c - d, a - b
    gamma = transfer - natural
    effects = np.column_stack((natural, transfer, gamma, -gamma))
    groups = defaultdict(list)
    for i, label in enumerate(strata if strata is not None else [None] * n):
        groups[label].append(i)
    rng = np.random.default_rng(bootstrap_seed)
    bootstrap = np.zeros((resamples, effects.shape[1]))
    for indices in groups.values():
        indices = np.asarray(indices)
        sampled = indices[rng.integers(len(indices), size=(resamples, len(indices)))]
        bootstrap += effects[sampled].sum(axis=1)
    interval = np.quantile(bootstrap / n, (0.025, 0.975), axis=0) if n else None
    denominators = (np.mean(c), np.mean(a), np.mean(a / 2 + c / 2), np.mean(a / 2 + c / 2)) if n else (0,) * 4
    result = {"n": n, "wilcoxon_p": (float(wilcoxon(gamma).pvalue) if np.any(gamma) else 1.0) if n else None}
    for j, (name, baseline) in enumerate(zip(("G_nat", "G_tr", "Gamma", "I"), denominators, strict=True)):
        mean = float(effects[:, j].mean()) if n else None
        result[name] = {"mean": mean, "median": float(np.median(effects[:, j])) if n else None,
                        "relative_percent": 100 * mean / float(baseline) if baseline else None,
                        "bootstrap_ci_95": interval[:, j].tolist() if n else None}
    result["bootstrap_ci_95"] = result["Gamma"]["bootstrap_ci_95"]
    return result


@lru_cache(maxsize=128)
def _configured_rule(task, structure, program):
    config = SolverConfig(task, dict(structure), True)
    return config, task_adapters.compile_configured_program(task, config, program)


def _obp_diagnostics(items, capacity, meta, opportunities, config):
    openings = np.asarray(meta["bin_open_trace"], dtype=np.int64)
    diagnostics = {
        "new_bin_opening_rate": float(openings.mean()),
        "new_bin_open_count": int(openings.sum()),
        "proactive_opportunities": int(np.count_nonzero(opportunities)),
    }
    diagnostics["proactive_open_count"] = int(openings @ opportunities)
    diagnostics["proactive_opening_rate"] = (
        diagnostics["proactive_open_count"] / diagnostics["proactive_opportunities"]
        if diagnostics["proactive_opportunities"] else None
    )
    if config.slots["guard_mode"] == "relaxed_guard":
        _, baseline = obp_v2.run_obp_v2(items, capacity, obp_v2.CLASSIC_BEST_FIT_V2,
                                         capture_merge_sequence=True)
        bf = np.cumsum(baseline["bin_open_trace"])
        allowance = 2 + bf // 100
        excess = np.cumsum(openings) - bf - allowance
        trace_matched = (
            np.array_equal(bf, meta["shadow_bf_prefix"])
            and np.array_equal(allowance, meta["allowance_prefix"])
        )
        diagnostics.update(
            guard_prefix_count=len(items),
            guard_prefix_safe=bool(trace_matched and np.all(excess <= 0)),
            guard_shadow_trace_matched=bool(trace_matched),
            guard_max_excess_over_bound=int(np.max(excess)),
        )
    return diagnostics


def evaluate_case(task, case, convention, condition, structure, program, seed, iterations):
    """Evaluate one paired cell observation and independently verify its solution."""
    started = time.monotonic()
    config, hook = _configured_rule(task, tuple(structure.items()), program)
    diagnostics = {}
    if task == "cvrp":
        target = case["k_vehicles"] if condition == "exact_k" else None
        arrays = prepare_instance_arrays(case, convention)
        recreate = cvrp_sisr_v2._recreate
        recreate_calls = recreate_failures = 0

        def observe_recreate(*args):
            nonlocal recreate_calls, recreate_failures
            result = recreate(*args)
            recreate_calls += 1
            recreate_failures += not result
            return result

        # The two frozen configurations call the same kernel wrapper. Keep its
        # failure count separate from the solver's final capacity-repair counter.
        with patch.object(cvrp_sisr_v2, "_recreate", observe_recreate):
            routes, meta = task_adapters.run_cvrp_configured(
                *arrays, config=config, program=hook, max_iterations=iterations, seed=seed,
                fleet_mode=condition, target_k=target,
            )
        verified = verify_cvrp_solution(
            case, routes, distance_convention=convention,
            vehicle_limit_policy="strict_max_vehicles" if target is not None else "unconstrained",
        )
        valid = verified["valid"] and (target is None or verified["route_count"] == target)
        objective = verified["tour_length"] if valid else None
        reported = meta["tour_length"]
        diagnostics = {
            "recreate_fail_count": recreate_failures, "recreate_call_count": recreate_calls,
            "reported_failed_repairs": meta["failed_repairs"],
            "iterations_completed": meta["iterations_completed"],
            "target_k": target, "route_count": verified.get("route_count"),
        }
    elif task == "tsp":
        matrix = compute_tsp_distance_matrix(case["coordinates"], distance_convention=convention)
        constant = np.zeros(len(FEATURES), dtype=np.int64)
        variable_in_run = np.zeros(len(FEATURES), dtype=bool)
        calls, initial = 0, None

        def observe_edges(*features):
            nonlocal calls, initial
            values = np.asarray(features, dtype=np.float64)
            if initial is None:
                initial = values[:, 0].copy()
            constant[:] += np.all(values == values[:, :1], axis=1)
            variable_in_run[:] |= np.any(values != initial[:, None], axis=1)
            calls += 1
            return hook(*features)

        tour, meta = task_adapters.run_tsp_configured(
            matrix, observe_edges, config=config,
            template_options={"max_iterations": iterations, "seed": seed},
        )
        verified = verify_tsp_solution(case, tour, distance_convention=convention, expected_matrix=matrix)
        valid = verified["valid"]
        objective = verified["tour_length"] if valid else None
        reported = meta["best_cost"]
        diagnostics = {
            "perturbation_count": meta["kicks"], "feature_hook_calls": calls,
            "feature_constancy_rates": dict(zip(
                FEATURES, (constant / calls).tolist() if calls else [None] * len(FEATURES), strict=True)),
            "features_constant_over_run": dict(zip(
                FEATURES, (~variable_in_run).tolist() if calls else [None] * len(FEATURES), strict=True)),
        }
    else:
        items, capacity = case["items"], case["capacity"]
        opportunities = []

        def observe_bins(*features):
            marker = features[-1]
            opportunities.append(bool(len(marker) > 1 and marker[-1] == 1))
            return hook(*features)

        assignments, meta = task_adapters.run_obp_configured(
            items, capacity, observe_bins, config=config, capture_merge_sequence=True,
        )
        verified = obp_v2.verify_obp_v2(items, capacity, assignments, action_space=meta["action_space"])
        diagnostics = _obp_diagnostics(items, capacity, meta, np.asarray(opportunities, dtype=np.int64), config)
        valid = verified["valid"] and diagnostics.get("guard_prefix_safe", True)
        objective = verified["bins_used"] if valid else None
        reported = len(set(assignments))
    completed = (
        valid and objective is not None and math.isfinite(objective)
        and math.isclose(objective, reported, rel_tol=1e-12, abs_tol=1e-12)
    )
    return {"instance_id": case["instance_id"], "completed": completed,
            "objective": objective if completed else None,
            "failure": None if completed else "invalid_solution_or_objective",
            "elapsed_seconds": time.monotonic() - started, "diagnostics": diagnostics}


def _worker(connection):
    with connection:
        connection.send("ready")
        while True:
            payload = connection.recv()
            if payload is None:
                return
            try:
                row = evaluate_case(*payload)
            except Exception as exc:
                row = {"instance_id": payload[1]["instance_id"], "completed": False,
                       "objective": None, "failure": type(exc).__name__, "diagnostics": {}}
            connection.send(row)


class WatchdogPool:
    """Run one active case per process so a stalled solver can be terminated."""

    def __init__(self, workers, seconds):
        self.workers = workers
        self.seconds = seconds
        self.context = mp.get_context("spawn")
        self.processes = {}

    def _start(self):
        connection, peer = self.context.Pipe()
        process = self.context.Process(target=_worker, args=(peer,), daemon=True)
        process.start()
        peer.close()
        self.processes[connection] = process
        return connection

    def _stop(self, connection, *, terminate):
        process = self.processes.pop(connection)
        if terminate and process.is_alive():
            process.terminate()
        connection.close()
        process.join(timeout=5)
        if process.is_alive():
            process.kill()
            process.join()
        process.close()

    def close(self):
        for connection in list(self.processes):
            self._stop(connection, terminate=True)

    def map(self, payloads):
        pending = deque(enumerate(payloads))
        rows = [None] * len(pending)
        starting = {}
        for _ in range(min(self.workers, len(pending)) - len(self.processes)):
            connection = self._start()
            starting[connection] = time.monotonic() + self.seconds
        idle = set(self.processes) - starting.keys()
        active = {}

        def finish_failure(connection, reason):
            i, _ = active.pop(connection)
            rows[i] = {"instance_id": payloads[i][1]["instance_id"], "completed": False,
                       "objective": None, "failure": reason, "diagnostics": {}}
            self._stop(connection, terminate=True)
            if len(pending) > len(starting):
                replacement = self._start()
                starting[replacement] = time.monotonic() + self.seconds

        while pending or active:
            while pending and idle:
                connection = idle.pop()
                i, payload = pending.popleft()
                active[connection] = (i, time.monotonic() + self.seconds)
                try:
                    connection.send(payload)
                except (OSError, EOFError):
                    finish_failure(connection, "worker_exit")
            deadlines = [deadline for _, deadline in active.values()] + list(starting.values())
            if not deadlines:
                break
            ready = wait([*active, *starting], timeout=max(0, min(deadlines) - time.monotonic()))
            for connection in ready:
                if connection in starting:
                    if connection.recv() != "ready":
                        raise RuntimeError("Case worker failed to initialize")
                    starting.pop(connection)
                    idle.add(connection)
                    continue
                i, deadline = active[connection]
                try:
                    row = connection.recv()
                except (OSError, EOFError):
                    finish_failure(connection, "worker_exit")
                    continue
                active.pop(connection)
                if time.monotonic() > deadline or row.get("elapsed_seconds", 0) > self.seconds:
                    row.update(completed=False, objective=None, failure="watchdog_timeout")
                rows[i] = row
                idle.add(connection)
            now = time.monotonic()
            for connection, (_, deadline) in list(active.items()):
                if deadline <= now:
                    finish_failure(connection, "watchdog_timeout")
            if any(deadline <= now for deadline in starting.values()):
                raise RuntimeError("Case worker initialization timed out")
        for connection in starting:
            self._stop(connection, terminate=True)
        if any(row is None for row in rows):
            raise RuntimeError("Watchdog pool did not return every case")
        return rows


def _rule_roster(spec):
    rules = {"neutral": spec["h0"], "analytical": spec["h1_A"]}
    for champion in spec["h1_B"]:
        key = f"champion_{champion['seed']}"
        if key in rules or SolverConfig.from_dict(champion["selected_config"]).slots != spec["m1"]:
            raise ValueError("Frozen champion identity or native structure mismatch")
        rules[key] = champion
    if len(rules) != 5:
        raise ValueError("Expected a neutral rule, analytical rule, and three frozen champions")
    for rule in rules.values():
        if _sha(rule["program"].strip().encode("utf-8")) != rule["stripped_sha256"]:
            raise ValueError("Frozen rule program hash mismatch")
    return rules


def _failure_penalty(task, case, convention):
    if task == "cvrp":
        distances, _, _ = prepare_instance_arrays(case, convention)
        return 1 + 2 * (len(distances) - 1) * float(distances.max())
    if task == "tsp":
        distances = compute_tsp_distance_matrix(case["coordinates"], distance_convention=convention)
        return 1 + len(distances) * float(distances.max())
    return len(case["items"]) + 1


def _write_json(path, payload):
    validate_output_path(path, repo=REPO)
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def _elapsed_summary(rows):
    return {
        "planned": len(rows), "completed": sum(row["completed"] for row in rows),
        "completion_rate": sum(row["completed"] for row in rows) / len(rows),
        "mean_loss": float(np.mean([row["loss"] for row in rows])),
    }


def _cell_path(parent, fleet, label, rule_key, seed):
    return parent / f"{fleet}-{label}-{rule_key}-{seed if seed is not None else 'deterministic'}.json"


def _cell(task, cases, convention, label, fleet, slots, rule_key, rule, seed, iterations,
          penalties, provenance, parent, pool):
    path = _cell_path(parent, fleet, label, rule_key, seed)
    validate_output_path(path, repo=REPO)
    identity = _sha(_packed([provenance, path.stem, slots, rule["stripped_sha256"], iterations]))
    if path.is_file():
        record = json.loads(path.read_text(encoding="utf-8"))
        if (record["identity"] != identity
                or [row["instance_id"] for row in record["rows"]] != [case["instance_id"] for case in cases]):
            raise ValueError(f"Checkpoint identity mismatch at {path}")
        return record

    payloads = [
        (task, case, convention, fleet, slots, rule["program"], seed, iterations) for case in cases
    ]
    rows = pool.map(payloads)
    for row, penalty in zip(rows, penalties, strict=True):
        row["failure_penalty"] = penalty
        row["loss"] = row["objective"] if row["completed"] else penalty
    record = {
        "identity": identity, "structure": label, "fleet_mode": fleet if task == "cvrp" else None,
        "rule": rule_key, "solver_seed": seed, "rows": rows, **_elapsed_summary(rows),
    }
    if task == "cvrp":
        by_instance = {row["instance_id"]: row["diagnostics"].get("recreate_fail_count") for row in rows}
        record.update(
            recreate_fail_count=sum(count for count in by_instance.values() if count is not None),
            recreate_fail_count_by_instance=by_instance,
            recreate_fail_count_complete=all(count is not None for count in by_instance.values()),
        )
    _write_json(path, record)
    return record


def _subset(cases, observations, mask, protocol):
    ids = [case["instance_id"] for case, keep in zip(cases, mask, strict=True) if keep]
    strata = [
        case.get("cell") or case.get("spatial") or case.get("obp_regime") or "all"
        for case, keep in zip(cases, mask, strict=True) if keep
    ]
    sliced = observations[mask]
    results = paired_statistics(*sliced.T, strata=strata, bootstrap_seed=protocol["bootstrap_seed"],
                                resamples=protocol["bootstrap_resamples"])
    return {
        **results, "instance_ids": ids, "cell_loss": dict(zip(
            ("m0h0", "m0h1", "m1h0", "m1h1"), sliced.T.tolist(), strict=True)),
        "stratum_counts": {label: strata.count(label) for label in sorted(set(strata))},
    }


def _contrast(cases, matched_cells, spec):
    # Four cell vectors per solver seed. Average at the instance level first.
    finished = np.asarray([
        [[row["completed"] for row in cell["rows"]] for cell in cells] for cells in matched_cells
    ]).transpose(0, 2, 1)
    loss = np.asarray([
        [[row["loss"] for row in cell["rows"]] for cell in cells] for cells in matched_cells
    ], dtype=np.float64).transpose(0, 2, 1).mean(axis=0)
    common = np.all(finished, axis=(0, 2))
    return {
        "overall": _subset(cases, loss, np.ones(len(cases), dtype=bool), spec),
        "common_completed": _subset(cases, loss, common, spec),
        "cell_completion_rates": dict(zip(
            ("m0h0", "m0h1", "m1h0", "m1h1"), finished.mean(axis=(0, 1)).tolist(), strict=True)),
    }


def _panel_grid(task, spec, scope):
    if task == "cvrp":
        conditions = [(mode, mode, "m0") for mode in spec["fleet_modes"]]
    elif task == "obp":
        conditions = [(mode, "obp", mode) for mode in ("m0_open", "m0_guard")]
    else:
        conditions = [("tsp", "tsp", "m0")]
    seeds = spec["solver_seeds"] or [None]
    return conditions, seeds[:1] if scope == "smoke" else seeds


def _preflight_outputs(out_dir, panels, protocol, scope, parser):
    guard_output_path(out_dir / "two_by_two_summary.json", parser)
    for path in _figure_paths(out_dir / "interaction_effects"):
        guard_output_path(path, parser)
    for task, task_panels in panels.items():
        spec = protocol["tasks"][task]
        rules = _rule_roster(spec)
        conditions, seeds = _panel_grid(task, spec, scope)
        for name, _, _ in task_panels:
            if name != "primary":
                for path in _figure_paths(out_dir / f"interaction_effects_{name}"):
                    guard_output_path(path, parser)
            parent = out_dir / "cells" / scope / task / name
            for _, fleet, comparator in conditions:
                for seed, label, rule in product(seeds, (comparator, "m1"), rules):
                    guard_output_path(_cell_path(parent, fleet, label, rule, seed), parser)


def _panel_report(task, panel_name, suite, public_check, protocol, scope, out_dir, pool):
    spec = protocol["tasks"][task]
    rules = _rule_roster(spec)
    cases = suite["instances"]
    if scope == "smoke":
        cases = cases[:2]
    convention = suite.get("distance_convention", "euc_2d_float")
    case_ids = [case["instance_id"] for case in cases]
    if not case_ids or len(set(case_ids)) != len(case_ids):
        raise ValueError(f"Missing or repeated instance identities in {panel_name}")
    panel_hash = _sha(_packed(cases))
    provenance = [panel_hash, convention, protocol["per_case_watchdog_seconds"], _implementation_hash()]
    parent = out_dir / "cells" / scope / task / panel_name
    penalties = [_failure_penalty(task, case, convention) for case in cases]
    contrasts, stored = [], {}
    skips = []
    conditions, seeds = _panel_grid(task, spec, scope)
    for condition, fleet, comparator in conditions:
        if fleet == "exact_k" and not all(case.get("k_vehicles") is not None for case in cases):
            skips.append({"condition": condition, "reason": "no_frozen_target_k_for_every_instance"})
            continue
        cell_grid = {}
        for seed, label, rule_key in product(seeds, (comparator, "m1"), rules):
            key = (fleet, seed, label, rule_key)
            if key not in stored:
                stored[key] = _cell(
                    task, cases, convention, label, fleet, spec[label], rule_key, rules[rule_key],
                    seed, spec.get("max_iterations"), penalties, provenance, parent, pool,
                )
            cell_grid[seed, label, rule_key] = stored[key]
        for rule_key in rules:
            if rule_key == "neutral":
                continue
            matched = {
                seed: [cell_grid[seed, label, rule] for label in (comparator, "m1")
                       for rule in ("neutral", rule_key)]
                for seed in seeds
            }
            common_metadata = {"condition": condition, "rule": rule_key,
                               "rule_group": "A" if rule_key == "analytical" else "B",
                               "frozen_rule_seed": rules[rule_key].get("seed")}
            if task == "cvrp":
                common_metadata["treatment_attribution"] = "configuration_contrast_including_recreate_fail_control_flow"
            for seed, cells in matched.items():
                contrasts.append({**common_metadata, "solver_seed": seed,
                                  "solver_seed_aggregation": "deterministic" if seed is None else "single",
                                  "subsets": _contrast(cases, [cells], protocol)})
            if len(seeds) > 1:
                contrasts.append({**common_metadata, "solver_seed": None,
                                  "solver_seed_aggregation": "instance_average",
                                  "solver_seeds": seeds,
                                  "subsets": _contrast(cases, list(matched.values()), protocol)})
    subsets = [contrast["subsets"][name] for contrast in contrasts
               for name in ("overall", "common_completed")]
    tested = [subset for subset in subsets if subset["wilcoxon_p"] is not None]
    for subset in subsets:
        subset["wilcoxon_p_holm"] = None
    for subset, adjusted in zip(tested, holm_adjust([x["wilcoxon_p"] for x in tested]), strict=True):
        subset["wilcoxon_p_holm"] = adjusted
    return {
        "task": task, "panel": panel_name, "panel_role": "new" if panel_name == "primary" else "fixed_reassessment",
        "distance_convention": convention if task != "obp" else None,
        "instance_count": len(cases), "panel_sha256": panel_hash,
        "disjointness": public_check, "holm_family_size": len(tested),
        "cells": list(stored.values()), "contrasts": contrasts, "skipped_conditions": skips,
        "rule_provenance": {
            name: {key: value for key, value in rule.items() if key != "program"}
            for name, rule in rules.items()
        },
    }


@lru_cache(maxsize=1)
def _implementation_hash():
    files = [Path(__file__), Path(task_adapters.__file__), Path(cvrp_sisr_v2.__file__),
             Path(tsp_v2.__file__), Path(obp_v2.__file__),
             REPO / "agent_skill_loop/interface_design/_sisr_v2_kernels.py"]
    return _sha(_packed([_sha(path.read_bytes()) for path in files]))


def _figure_font(font_path):
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfbase.ttfonts import TTFont

    if font_path is None and os.environ.get("WINDIR"):
        candidate = validate_public_input_path(Path(os.environ["WINDIR"]) / "Fonts/msyh.ttc", repo=REPO)
        if candidate.is_file():
            font_path = candidate
    if font_path is not None:
        font_path = validate_public_input_path(font_path, repo=REPO)
        name = "Microsoft YaHei" if font_path.name.lower() == "msyh.ttc" else "Chinese plot font"
        pdfmetrics.registerFont(TTFont(name, str(font_path)))
        return name
    font = UnicodeCIDFont("STSong-Light")
    pdfmetrics.registerFont(font)
    return font.fontName


def _figure_paths(target):
    return target.with_suffix(".pdf"), target.with_suffix(".svg")


def _plot_summary(panels, target, font, smoke):
    from reportlab.graphics import renderPDF, renderSVG
    from reportlab.graphics.shapes import Circle, Drawing, Line, Rect, String
    from reportlab.lib.colors import HexColor, white

    ink = HexColor("#202F39")
    muted = HexColor("#566875")
    grid = HexColor("#DFE5E7")
    teal = HexColor("#117A73")
    width = 326 * len(panels) + 24
    drawing = Drawing(width, 395)
    drawing.add(Rect(0, 0, width, 395, fillColor=white, strokeColor=None))

    def label(x, y, value, size=9, color=ink, anchor="start"):
        drawing.add(String(x, y, value, fontName=font, fontSize=size,
                           fillColor=color, textAnchor=anchor))

    def line(x1, y1, x2, y2, color=grid, width=0.8):
        drawing.add(Line(x1, y1, x2, y2, strokeColor=color, strokeWidth=width))

    if smoke:
        subtitle = "试运行面板"
    else:
        subtitle = "新评估面板" if panels[0]["panel_role"] == "new" else "既有固定测试集复评"
    label(23, 367, subtitle + "的结构与规则交互效应", 15)
    label(23, 348, "均值与百分之九十五置信区间", 9, muted)
    for i, panel in enumerate(panels):
        task = panel["task"]
        left = 23 + 326 * i
        plot_start, plot_end = left + 105, left + 301
        label(left, 321, TITLE[task], 12)
        selected = [row for row in panel["contrasts"]
                    if row["solver_seed_aggregation"] in ("instance_average", "deterministic")
                    or (smoke and row["solver_seed_aggregation"] == "single")]
        intervals = [subset["I"]["bootstrap_ci_95"] for row in selected
                     for key, subset in row["subsets"].items()
                     if key != "cell_completion_rates" and subset["I"]["bootstrap_ci_95"] is not None]
        bound = max((abs(value) for interval in intervals for value in interval), default=0) or 1.0
        magnitude = 10 ** math.floor(math.log10(bound))
        extent = next(t for t in (1, 2, 2.5, 5, 10, 20) if t >= bound / magnitude * 1.04) * magnitude

        def x_coordinate(value):
            return (plot_start + plot_end) / 2 + (plot_end - plot_start) * value / (2 * extent)

        for tick in np.linspace(-extent, extent, 5):
            x = x_coordinate(float(tick))
            line(x, 65, x, 299, color=muted if tick == 0 else grid)
            label(x, 51, f"{tick:.3g}".replace("-", "−"), 8, muted, "middle")
        axis_unit = "用箱数" if task == "obp" else "距离单位"
        label((plot_start + plot_end) / 2, 34, f"损失降幅之差（{axis_unit}）", 8, muted, "middle")
        champion_well = {
            row["frozen_rule_seed"]: j + 1
            for j, row in enumerate(
                [dict(frozen_rule_seed=seed) for seed in sorted(
                    {r["frozen_rule_seed"] for r in selected if r["frozen_rule_seed"] is not None}
                )]
            )
        }
        y, prior = 298, None
        for row in selected:
            condition = row["condition"]
            if condition != prior and CONDITION[condition]:
                if prior is not None:
                    y -= 4
                label(left, y, CONDITION[condition], 9, muted)
                y -= 17
            prior = condition
            rank = champion_well.get(row["frozen_rule_seed"])
            rule_label = "解析规则" if rank is None else f"演化规则{'一二三'[rank - 1]}"
            label(left + (9 if CONDITION[condition] else 0), y - 4, rule_label)
            for key, dy, color, fill in (
                ("overall", 3, ink, ink), ("common_completed", -5, teal, white),
            ):
                result = row["subsets"][key]["I"]
                if result["mean"] is None:
                    continue
                lo, hi = result["bootstrap_ci_95"]
                start, end = x_coordinate(lo), x_coordinate(hi)
                yy = y + dy
                line(start, yy, end, yy, color, 1.05)
                line(start, yy - 2, start, yy + 2, color, 1.05)
                line(end, yy - 2, end, yy + 2, color, 1.05)
                drawing.add(Circle(x_coordinate(result["mean"]), yy, 2.6, strokeColor=color,
                                   strokeWidth=0.9, fillColor=fill))
            y -= 24
    for x, color, fill, name in ((26, ink, ink, "全部实例"), (102, teal, white, "共同完成实例")):
        drawing.add(Circle(x, 17, 2.8, strokeColor=color, fillColor=fill))
        label(x + 7, 14, name, 8, muted)
    pdf_path, svg_path = _figure_paths(target)
    for path in (pdf_path, svg_path):
        validate_output_path(path, repo=REPO)
    renderPDF.drawToFile(drawing, str(pdf_path))
    svg = renderSVG.drawToString(drawing)
    # Render SVG text using a portable fallback list while retaining vector marks.
    svg = svg.replace(f"font-family: {font}", f"font-family: '{font}', 'Noto Sans CJK SC', sans-serif")
    atomic_write_text(svg_path, svg)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks", default=",".join(TASKS))
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--suite-scope", choices=("primary", "all", "smoke"), default="primary")
    parser.add_argument("--include-existing-fixed-tests", action="store_true")
    parser.add_argument("--out-dir", type=Path, default=OUT_DIR)
    parser.add_argument("--custody-attestation", type=Path,
                        help="Exported JSON attestation for one task, or an attestations list for multiple tasks")
    parser.add_argument("--font-path", type=Path)
    args = parser.parse_args(argv)
    tasks = list(dict.fromkeys(task.strip() for task in args.tasks.split(",")))
    if not all(task in TASKS for task in tasks) or args.workers < 1:
        parser.error("Choose cvrp,tsp,obp tasks and a positive --workers value")
    if args.suite_scope == "smoke" and args.include_existing_fixed_tests:
        parser.error("The smoke scope uses only the new panels")
    out_dir = guard_output_path(args.out_dir, parser)
    if args.font_path is not None:
        try:
            args.font_path = validate_public_input_path(args.font_path, repo=REPO)
        except ValueError as exc:
            parser.error(str(exc))

    protocol_file = WAVE1 / "preregistration_protocol.json"
    protocol = load_protocol(protocol_file)["two_by_two"]
    # Keep the complete frozen record available for panel generation and manifest lookup.
    frozen = {"two_by_two": protocol}
    attestations = _load_attestations(args.custody_attestation, tasks) if args.custody_attestation else {}
    include_existing = args.include_existing_fixed_tests or args.suite_scope == "all"
    panels_by_task = {}
    for task in tasks:
        panel = generate_panel(task, frozen)
        check = check_disjointness(task, panel, frozen, custody_attestation=attestations.get(task))
        if not check["disjoint"]:
            raise ValueError(f"The new panel for {task} overlaps public comparison inputs")
        panels = [("primary", {"instances": panel}, check)]
        if include_existing:
            panels.extend((name, suite, None) for name, suite in _existing_tests(task, frozen))
        panels_by_task[task] = panels
    _preflight_outputs(out_dir, panels_by_task, protocol, args.suite_scope, parser)
    reports = []
    pool = WatchdogPool(args.workers, protocol["per_case_watchdog_seconds"])
    try:
        for task, panels in panels_by_task.items():
            for name, suite, outcome in panels:
                print(f"{task}: {name}", flush=True)
                reports.append(_panel_report(task, name, suite, outcome, protocol,
                                             args.suite_scope, out_dir, pool))
    finally:
        pool.close()
    payload = {
        "preregistration_sha256": _sha(protocol_file.read_bytes()),
        "implementation_sha256": _implementation_hash(),
        "suite_scope": args.suite_scope, "included_fixed_reassessments": include_existing,
        "sign_convention": protocol["sign_convention"],
        "failure_penalty_formulas": protocol["failure_penalty_formulas"],
        "per_case_watchdog_seconds": protocol["per_case_watchdog_seconds"],
        "bootstrap_seed": protocol["bootstrap_seed"], "bootstrap_resamples": protocol["bootstrap_resamples"],
        "bootstrap_stratification": "design cell where available; spatial regime or unstratified otherwise",
        "holm_scope": "all inferential tests within each task and panel, across rules, modes, seeds and subsets",
        "relative_percent_denominators": {
            "G_nat": "mean native neutral loss", "G_tr": "mean comparator neutral loss",
            "Gamma": "mean of the two neutral means", "I": "mean of the two neutral means",
        },
        "panels": reports,
    }
    _write_json(out_dir / "two_by_two_summary.json", payload)
    font = _figure_font(args.font_path)
    primary = [report for report in reports if report["panel"] == "primary"]
    _plot_summary(primary, out_dir / "interaction_effects", font, smoke=args.suite_scope == "smoke")
    for report in reports:
        if report["panel_role"] == "fixed_reassessment":
            _plot_summary([report], out_dir / f"interaction_effects_{report['panel']}", font, smoke=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
