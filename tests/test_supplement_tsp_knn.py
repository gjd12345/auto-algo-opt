from __future__ import annotations

import numpy as np

from agent_skill_loop.cvrp_workbench.tsp_obp import compute_tsp_distance_matrix
from agent_skill_loop.interface_design.eval_worker import _handle_request
from agent_skill_loop.interface_design.planner import build_interface_design
from agent_skill_loop.interface_design.templates import get_template_spec
from agent_skill_loop.interface_design.tsp_templates import (
    TSP_GUIDED_INSERTION,
    TSP_GUIDED_INSERTION_KNN,
    _nearest_neighbors,
    _tour_length,
    run_tsp_guided_insertion_2opt_v1,
    run_tsp_guided_insertion_knn_2opt_v2,
)
from agent_skill_loop.interface_design.validator import InterfaceValidator


class _LocalEvaluator:
    def evaluate(self, **request):
        request["solve_deadline_ms"] = request.pop("instance_time_budget_ms")
        return _handle_request(request)


def _matrix(n):
    coordinates = np.random.default_rng(101).uniform(size=(n, 2))
    return compute_tsp_distance_matrix(coordinates, distance_convention="euc_2d_float")


def _farthest(unvisited, nearest, costs):
    assert not any(values.flags.writeable for values in (unvisited, nearest, costs))
    return nearest


def test_knn_registered_and_validated_with_same_hook_as_frozen_v1():
    original = get_template_spec(TSP_GUIDED_INSERTION, "v1")
    design = build_interface_design(TSP_GUIDED_INSERTION_KNN, "v2")

    assert original.template_source_sha256 == "4d278295fa2fe6f600c726b2648a7429037f725011f7d204b2a3e3ba0ae43f37"
    assert original.hook_signature == design.hook_signature
    report = InterfaceValidator(evaluator=_LocalEvaluator()).validate(design)
    assert report.passed, report.failures


def test_knn_uses_all_slots_when_neighbors_cover_instance_and_breaks_cutoff_ties():
    distances = _matrix(24)
    _, original = run_tsp_guided_insertion_2opt_v1(
        distances, _farthest, time_budget_ms=None, capture_merge_sequence=True,
    )
    _, pruned = run_tsp_guided_insertion_knn_2opt_v2(
        distances, _farthest, time_budget_ms=None, capture_merge_sequence=True,
    )
    tied = _nearest_neighbors(np.ones((34, 34)), 32, None)

    assert tied[0].tolist() == list(range(1, 33))
    assert tied[33].tolist() == list(range(32))
    assert pruned["knn_k"] == 23
    assert pruned["construction_actions"] == original["construction_actions"]


def test_knn_preserves_verified_incumbent_during_deadline_exit(monkeypatch):
    from agent_skill_loop.interface_design import tsp_templates

    distances = _matrix(45)
    now = 0.0

    def timed_hook(unvisited, nearest, costs):
        nonlocal now
        now = 0.496
        return _farthest(unvisited, nearest, costs)

    monkeypatch.setattr(tsp_templates.time, "perf_counter", lambda: now)
    tour, meta = run_tsp_guided_insertion_knn_2opt_v2(
        distances, timed_hook, time_budget_ms=500, capture_merge_sequence=True,
    )

    assert sorted(tour) == list(range(45))
    assert meta["knn_k"] == 32
    assert meta["voluntary_anytime_return"] and not meta["budget_exhausted"]
    assert meta["return_margin_ms"] > 0
    assert meta["hook_call_count"] == 1 and meta["construction_actions"] == []
    assert meta["anytime_curve"]["500"] == _tour_length(distances, tour)
