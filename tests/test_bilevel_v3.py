"""Contracts for the external-KB bilevel engine and its two entry points."""
from __future__ import annotations

import hashlib
import inspect
import json
import math
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from agent_skill_loop.bilevel_v3 import outer_orchestrator as outer
from agent_skill_loop.bilevel_v3 import task_adapters as adapters
from agent_skill_loop.bilevel_v3.budget_ledger import STAGE1, STAGE2, BilevelBudgetLedger
from agent_skill_loop.bilevel_v3.kb_adapter import (
    DEFAULT_KB_MANIFEST_SHA256, DEFAULT_KB_RELEASE_DIR, DEFAULT_KB_RELEASE_ID, KbAdapter,
)
from agent_skill_loop.bilevel_v3.prompt_safety import contains_frozen_name
from agent_skill_loop.bilevel_v3.solver_spaces import (
    SolverConfig, champion_config, enumerate_legal_configs, neutral_probe_program,
    normalize_problem_family, repair_proposed_configs, validate_solver_config,
)
from agent_skill_loop.cvrp_workbench.protocol import prepare_instance_arrays, verify_cvrp_solution
from agent_skill_loop.cvrp_workbench.tsp_obp import compute_tsp_distance_matrix, verify_tsp_solution
from agent_skill_loop.interface_design import cvrp_sisr_v2 as cvrp
from agent_skill_loop.interface_design import obp_v2 as obp
from agent_skill_loop.interface_design import tsp_v2 as tsp
from tools import eval_bilevel_v3 as evaluation
from tools import multi_task_mux, run_bilevel_v3 as runner
from tools.run_obp_v2_evolution import _normalize_program as normalize_obp_program


ROOT = Path(__file__).resolve().parents[1]
TASKS = ("cvrp", "tsp", "obp")
CVRP_CASE = {
    "instance_id": "synthetic-routing",
    "depot": [0, 0],
    "customer_coordinates": [[1, 0], [2, 1], [1, 2], [-1, 0], [-2, -1], [-1, -2]],
    "demands": [2, 3, 4, 4, 3, 2],
    "capacity": 10,
    "k_vehicles": 2,
}
TSP_CASE = {"instance_id": "synthetic-cycle", "coordinates": [[0, 0], [1, 0], [0, 2]]}
OBP_ITEMS = [3.5, 7.25, 2.75, 6.5, 2.5, 2.25, 1.75, 5.0, 4.0, 1.0]


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _events(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _verify_cvrp(case, routes, info, fleet_size=None):
    verified = verify_cvrp_solution(case, routes)
    assert verified["valid"], verified
    if fleet_size is not None:
        assert len(routes) == fleet_size
    assert verified["tour_length"] == pytest.approx(info["tour_length"])


def test_source_and_inner_prompt_leakage_policy():
    forbidden = re.compile(
        r"cvrplib|set[\s_-]+x|a\s*/\s*b\s*/\s*p|blind[\s_-]+120|tsplib|"
        r"weibull|bpplib|eoh[-\s_]s[\s_-]+256|hard[\s_-]+large|"
        r"cvrp_v2_(?:dev|select)|tsp_m31_(?:dev|select)|obp_v2_(?:dev|select)",
        re.I,
    )
    sources = [*(ROOT / "agent_skill_loop" / "bilevel_v3").glob("*.py"),
               ROOT / "tools" / "run_bilevel_v3.py"]
    for path in sources:
        if path.name == "prompt_safety.py":
            continue  # The shared filter defines the names that it rejects.
        assert not forbidden.search(path.read_text(encoding="utf-8-sig")), path

    inner_source = inspect.getsource(outer._Search._inner_prompt)
    assert "self.kb.fetch_cards(" in inner_source
    assert not contains_frozen_name(inner_source)
    assert not re.search(r"THEOREM_|CLASSIC_|prompt_guidance|catalog\[", inner_source)
    calls = []

    def fetch(ids, *, purpose):
        calls.append((ids, purpose))
        return [{"id": cid, "body": f"DYNAMIC-VERIFIED-CARD-TEXT {cid}"} for cid in ids]

    config = validate_solver_config("obp", {
        "feature_profile": "residual_only", "action_space": "open_aware", "guard_mode": "none",
    })
    search = SimpleNamespace(
        task=config.problem_family, kb=SimpleNamespace(fetch_cards=fetch), profile={"size": 4},
        catalog=[{"id": "operator", "card_role": "atomic_operator", "slot": "feature_profile",
                  "option_value": "residual_only"}],
        state={"activated_card_ids": ["active"], "archive": [], "history": [{"score": 2, "status": "ok"}],
               "restart_guidance": "OUTER-RESTART-TEXT", "active_config": config.to_dict()},
    )
    rendered = outer._Search._inner_prompt(search, {"symptoms": ["unrendered-tag"], "counter": 3})
    assert calls == [(["operator", "active"], "inner_prompt")]
    payload = json.loads(rendered[rendered.index("{"):])
    assert payload["activated_cards"] == [{"id": "active", "body": "DYNAMIC-VERIFIED-CARD-TEXT active"}]
    assert payload["dev_diagnostics"] == {"counter": 3}
    assert payload["restart_guidance"] == "OUTER-RESTART-TEXT"
    assert payload["active_config"] == {
        **config.to_dict(), "operator_cards": [{"id": "operator", "body": "DYNAMIC-VERIFIED-CARD-TEXT operator"}],
    }
    assert payload["elite_parents"] == [{"program": neutral_probe_program("obp", config), "dev_metrics": None}]
    semantics = " ".join(payload["active_semantics"])
    assert all(text in semantics for text in ("3..12", "read-only zero", "0:3", "position 13", "proactive", "Higher score"))
    assert payload["evolution_directive"]["id"] == "E1"

    # Only the four best parents of the active config reach the repair prompt.
    search.state["archive"] = [
        {"solver_config": config.to_dict(), "program": f"def hook(x): return x + {i}",
         "dev_metrics": {"score": i}} for i in range(5, 0, -1)
    ] + [{"solver_config": champion_config("obp").to_dict(), "program": "wrong parent",
           "dev_metrics": {"score": 0}}]
    search.state["history"].append({
        "status": "compile_error", "repair_context": {
            "program": "def hook(x): return (", "error_type": "SyntaxError",
            "error_message": "'(' was never closed",
        },
    })
    rendered = outer._Search._inner_prompt(search, {})
    payload = json.loads(rendered[rendered.index("{"):])
    assert payload["evolution_directive"]["id"] == "E2"
    assert payload["elite_parents"] == [
        {"program": f"def hook(x): return x + {i}", "dev_metrics": {"score": i}} for i in range(1, 5)
    ]
    assert payload["repair_context"] == search.state["history"][-1]["repair_context"]

    for task, slot, option, expected in (
        ("cvrp", "local_search", "full_cross_route", (
            "removal_saving_norm, route_detour_norm and route_shell_excess favor removal",
            "Larger regret2_norm means more urgent insertion",
            "delta_len_norm, marginal_detour_norm, radius_increase_norm and overload_frac mean higher insertion cost",
        )),
        ("online_bin_packing", "action_space", "anyfit", (
            "after_norm = rem_norm - item_norm", "[0, 1]", "-after_norm ranks bins by Best-Fit",
            "after_norm <= 1e-12", "score strictly above every non-exact fit",
            "surv_before and surv_after are empirical P(X > r)", "larger surv_after means greater dead-zone risk",
            "surv_after == 1.0", "exempt exact fits", "match_tight_before, match_tight_after and match_wide_after",
            "favor complementary matches", "delta_deadzone and delta_comp_pot", "More negative is better",
            "mean_seen, std_seen and frac_large_seen", "observed prefix", "is_new_bin is 1.0", "0.0 for an existing bin",
            "no existing bin fits",
        )),
        ("tsp", "candidate_graph", "geometric_knn", (
            "Larger edge_len_norm, alpha_norm, alpha_rank_u and alpha_rank_v indicate more likely suboptimal edges",
            "penalty_norm in an increasing positive denominator damps repeated penalties", "neutral sentinels",
        )),
    ):
        config = next(c for c in enumerate_legal_configs(task) if c.slots[slot] == option)
        search.task = config.problem_family
        search.state["active_config"] = config.to_dict()
        rendered = outer._Search._inner_prompt(search, {})
        assert not contains_frozen_name(rendered)
        grammar = rendered[:rendered.index("{")]
        for name, args in adapters.hook_signatures(task).items():
            assert f"def {name}({', '.join(args)}):" in grammar
        assert all(text in grammar for text in (
            "finite", "read-only", "1D", "float64", "identical length", "np.asarray", ".astype()",
            "keyword arguments", "positional", "2 to 10", "<= 300", "AST nodes", "np.abs(x)",
            "np.sqrt(x)", "np.log1p(x)", "np.exp(x)", "np.tanh(x)", "np.maximum(a, b)",
            "np.minimum(a, b)", "np.clip(x, lo, hi)", "np.where(cond, a, b)", "np.mean(x)",
            "np.std(x)", "np.nan_to_num(x)",
        ))
        payload = json.loads(rendered[rendered.index("{"):])
        semantics = " ".join(payload["active_semantics"])
        assert all(text in semantics for text in expected)
        if task == "tsp":
            assert all(column in rendered for column in ("alpha_norm", "dual_gap_norm", "alpha_rank_u", "alpha_rank_v"))


def test_direct_pinned_kb_catalog_fetch_and_boundary_audit(tmp_path):
    adapter = KbAdapter(tmp_path, release_dir=ROOT / DEFAULT_KB_RELEASE_DIR)
    assert adapter.release_id == DEFAULT_KB_RELEASE_ID
    assert adapter.manifest_sha256 == DEFAULT_KB_MANIFEST_SHA256
    catalogs = [adapter.list_card_catalog(task) for task in TASKS]
    assert list(map(len, catalogs)) == [13, 11, 12]
    assert catalogs[2] == adapter.list_card_catalog("online_bin_packing")
    for catalog in catalogs:
        assert [card["id"] for card in catalog] == sorted({card["id"] for card in catalog})
        assert all(set(card) == {"id", "card_role", "slot", "option_value", "evolvable",
                                "title", "summary", "failure_symptoms"} for card in catalog)
    card = catalogs[0][-1]
    [entry] = adapter.fetch_cards([card["id"]], purpose="test_fetch")
    assert entry["id"] == card["id"] and entry["title"] == card["title"]
    assert entry["bilevel_meta"] == entry["attributes"]["bilevel_meta"]
    assert entry["body"].startswith("#") and len(entry["body"]) > len(card["summary"])
    symptoms = {"stagnation", "compile_or_runtime_error", "nonfinite_score"}
    expected = sorted(
        ((-len(symptoms.intersection(choice["failure_symptoms"])), choice["id"])
         for choice in catalogs[0] if choice["card_role"] == "boundary_physics"
         and symptoms.intersection(choice["failure_symptoms"])),
    )
    assert [entry["id"] for entry in adapter.search_boundary_cards("cvrp", symptoms)] == [
        card_id for _, card_id in expected
    ]
    audit = _events(tmp_path / "agent_artifacts" / "kb_events.jsonl")
    fetch, search = next(row for row in audit if row.get("purpose") == "test_fetch"), audit[-1]
    assert fetch["op"] == "fetch_cards" and fetch["card_ids"] == [card["id"]]
    assert search["op"] == "search_boundary_cards" and search["problem_family"] == "cvrp"
    assert search["symptoms"] == sorted(symptoms) and search["matched_card_ids"] == [
        card_id for _, card_id in expected
    ]
    assert all(row["timestamp"] and row["release_id"] == DEFAULT_KB_RELEASE_ID
               and row["manifest_sha256"] == DEFAULT_KB_MANIFEST_SHA256 for row in (fetch, search))
    with pytest.raises(ValueError, match="unknown bilevel card"):
        adapter.fetch_cards(["missing"])
    with pytest.raises(ValueError, match="manifest_sha256_mismatch"):
        KbAdapter(tmp_path, release_dir=ROOT / DEFAULT_KB_RELEASE_DIR, manifest_sha256="0" * 64)


def test_cvrp_champion_exact_v2_parity():
    args = prepare_instance_arrays(CVRP_CASE)
    options = dict(max_iterations=10, fleet_mode="exact_k", target_k=2, seed=91)
    routes, meta = adapters.run_cvrp_configured(*args, config=champion_config("cvrp"), **options)
    expected_routes, expected_meta = cvrp.run_sisr_v2(*args, **options)
    assert routes == expected_routes
    assert meta == expected_meta
    _verify_cvrp(CVRP_CASE, routes, meta, 2)


def test_tsp_champion_exact_v2_parity():
    points = np.random.default_rng(7).uniform(size=(10, 2))
    matrix = compute_tsp_distance_matrix(points)
    options = dict(template_options={"max_iterations": 12, "seed": 91}, capture_merge_sequence=True)
    assert adapters.run_tsp_configured(matrix, config=champion_config("tsp"), **options) == (
        tsp.tsp_v2_alpha_gls(matrix, **options)
    )


@pytest.mark.parametrize("space", ["anyfit", "open_aware"])
@pytest.mark.parametrize("guard,b0,eps", [("none", None, None), ("tight_guard", 1, .005),
                                          ("relaxed_guard", 2, .01)])
def test_obp_full_feature_v2_parity(space, guard, b0, eps):
    config = validate_solver_config("obp", {"action_space": space, "guard_mode": guard,
                                             "feature_profile": "full_complementary"})
    source = neutral_probe_program("obp", config)
    space_v2 = space if b0 is None else f"guarded_{space}"
    hook = obp.compile_obp_v2_program(source, action_space=space_v2)
    guard_options = {} if b0 is None else {"b0": b0, "eps": eps}
    expected, _ = obp.run_obp_v2(OBP_ITEMS, 10, hook, action_space=space_v2, **guard_options)
    actual, _ = adapters.run_obp_configured(OBP_ITEMS, 10, config=config, program=source)
    assert actual == expected
    assert obp.verify_obp_v2(OBP_ITEMS, 10, actual, action_space=space_v2)["bins_used"] == len(set(expected))


@pytest.mark.parametrize("task,count,evolvable", [("cvrp", 18, 16), ("tsp", 12, 12), ("obp", 12, 12)])
def test_execute_all_legal_solver_configs(task, count, evolvable):
    configs = enumerate_legal_configs(task)
    assert len(configs) == len({config.config_id for config in configs}) == count
    assert sum(config.evolvable for config in configs) == evolvable
    assert repair_proposed_configs(task, [{}, configs[0].to_dict(), configs[0].to_dict()])[0] == configs[0]
    for config in configs:
        assert SolverConfig.from_dict(config.to_dict()) == config
        with pytest.raises(TypeError):
            config.slots["illegal"] = "mutation"
        source = neutral_probe_program(task, config)
        adapters.compile_configured_program(task, config, source)
        if task == "cvrp":
            for mode in ("free_fleet", "exact_k"):
                routes, meta = adapters.run_cvrp_configured(
                    *prepare_instance_arrays(CVRP_CASE), config=config, program=source,
                    max_iterations=3, fleet_mode=mode, target_k=2,
                )
                _verify_cvrp(CVRP_CASE, routes, meta, 2 if mode == "exact_k" else None)
            assert config.evolvable == (config.slots["destroy"] != "none")
        elif task == "tsp":
            matrix = compute_tsp_distance_matrix(TSP_CASE["coordinates"])
            tour, meta = adapters.run_tsp_configured(
                matrix, config=config, program=source, template_options={"max_iterations": 3},
            )
            verified = verify_tsp_solution(TSP_CASE, tour)
            assert verified["valid"]
            assert verified["tour_length"] == pytest.approx(meta["best_cost"])
        else:
            assigned, meta = adapters.run_obp_configured(OBP_ITEMS, 10, config=config, program=source)
            assert obp.verify_obp_v2(OBP_ITEMS, 10, assigned, action_space=meta["action_space"])["valid"]


def test_strict_exact_cvrp_discards_a_partial_recreation(monkeypatch):
    case = dict(CVRP_CASE, demands=[3, 3, 3, 4, 3, 4])
    config = validate_solver_config("cvrp", {
        **champion_config("cvrp").slots, "infeasible_excursion": "strict_feasible",
    })
    monkeypatch.setattr(cvrp, "run_cvrp_parallel_merge_static_v1",
                        lambda *a, **k: ([[0, 1, 2, 4, 0], [0, 3, 5, 6, 0]], {}))
    # Route loads are .6/.7 after removal. Inserting the .3 into the .6
    # route first strands the .4 customer, although a feasible placement existed.
    monkeypatch.setattr(cvrp, "_ruin", lambda *a: ([[1, 2], [3, 4]], [5, 6], {0, 1}))
    refresh, actions, descend = (cvrp.kernels.refresh_insertions, cvrp.kernels.insertion_actions,
                                 cvrp.kernels.local_search)
    refresh_limits, ranking_penalties, search_options = [], [], []

    def refresh_spy(*args):
        refresh_limits.append(args[7])
        return refresh(*args)

    def actions_spy(*args):
        ranking_penalties.append(args[10])
        return actions(*args)

    def search_spy(*args, **kwargs):
        search_options.append((kwargs["limit"], kwargs["penalty"]))
        return descend(*args, **kwargs)

    monkeypatch.setattr(cvrp.kernels, "refresh_insertions", refresh_spy)
    monkeypatch.setattr(cvrp.kernels, "insertion_actions", actions_spy)
    monkeypatch.setattr(cvrp.kernels, "local_search", search_spy)
    program = cvrp._program("radial_norm * 0.0", "-after_load_frac")
    routes, meta = adapters.run_cvrp_configured(
        *prepare_instance_arrays(case), config=config, program=program,
        fleet_mode="exact_k", target_k=2, max_iterations=1,
    )
    _verify_cvrp(case, routes, meta, 2)
    assert meta["failed_repairs"] == 1 and meta["accepted_infeasible"] == 0
    assert refresh_limits == [1.0, 1.0, 1.0]
    assert ranking_penalties == [0.0, 0.0]
    assert search_options == [(1.0, 0.0)]  # Only the incumbent initialization descends.


def test_geometric_tsp_zero_scale_dual_sentinels_and_three_opt(monkeypatch):
    config = validate_solver_config("tsp", {
        **champion_config("tsp").slots, "candidate_graph": "geometric_knn",
    })

    def forbid_alpha(*args, **kwargs):
        pytest.fail("geometric graph invoked Held-Karp")

    search, mask = tsp.kernels.local_search, tsp.kernels.candidate_mask
    masks, passes, observations = [], [], []

    def mask_spy(neighbors):
        result = mask(neighbors)
        masks.append(result)
        return result

    def search_spy(tour, matrix, neighbors, penalties, weight, tol, present=None, **options):
        passes.append(options["use_three_opt"])
        if options["use_three_opt"]:
            assert weight == 0.0 and penalties.shape == (1, 1)
            assert present is masks[-1]
        else:
            assert weight > 0.0
        return search(tour, matrix, neighbors, penalties, weight, tol, present, **options)

    def hook(edge, alpha, rank_u, rank_v, gap, *rest):
        observations.append(edge)
        for array in (edge, alpha, gap):
            np.testing.assert_array_equal(array, np.zeros(3))
        for array in (rank_u, rank_v):
            np.testing.assert_array_equal(array, np.ones(3))
        return edge

    monkeypatch.setattr(tsp.kernels, "compute_held_karp_alpha_graph", forbid_alpha)
    monkeypatch.setattr(tsp.kernels, "candidate_mask", mask_spy)
    monkeypatch.setattr(tsp.kernels, "local_search", search_spy)
    tour, meta = adapters.run_tsp_configured(
        np.zeros((3, 3)), hook, config=config, template_options={"max_iterations": 2},
    )
    assert sorted(tour) == [0, 1, 2] and meta["best_cost"] == 0.0
    assert "L_1T" not in meta["diagnostics"]
    assert len(masks) == 1 and passes == [True, False, True, False, True]
    assert len(observations) == 2


@pytest.mark.parametrize("space", ["anyfit", "open_aware"])
def test_residual_obp_masks_exact_positions_and_is_online_and_scale_invariant(space, monkeypatch):
    config = validate_solver_config("obp", {
        "action_space": space, "guard_mode": "tight_guard", "feature_profile": "residual_only",
    })
    full = validate_solver_config("obp", {**config.slots, "feature_profile": "full_complementary"})
    unmasked, masked = [], []

    def scoring(trace):
        def score(*features):
            trace.append(features)
            return -features[2] - .35 * features[13]
        return score

    # Run the residual feature path through its compiled-hook injection point.
    monkeypatch.setattr(adapters, "_compile_obp", lambda *a: scoring(masked))
    observed, _ = adapters.run_obp_configured(
        OBP_ITEMS, 10.0, config=config, program=neutral_probe_program("obp", config),
    )
    direct, _ = adapters.run_obp_configured(OBP_ITEMS, 10.0, scoring(unmasked), config=full)
    assert observed == direct and masked and len(masked) == len(unmasked)
    for raw, residual in zip(unmasked, masked, strict=True):
        assert len(residual) == 14
        for pos in (0, 1, 2, 13):
            np.testing.assert_array_equal(residual[pos].view(np.uint64), raw[pos].view(np.uint64))
        for pos in range(3, 13):
            feature = residual[pos]
            assert feature.dtype == np.float64 and not feature.flags.writeable
            assert feature.shape == residual[0].shape
            np.testing.assert_array_equal(feature, 0.0)
            with pytest.raises(ValueError):
                feature.setflags(write=True)
    for cutoff in range(1, len(OBP_ITEMS) + 1):
        changed = [*OBP_ITEMS[:cutoff], *([9.5] * (len(OBP_ITEMS) - cutoff))]
        decisions, _ = adapters.run_obp_configured(changed, 10.0, scoring([]), config=config)
        assert decisions[:cutoff] == observed[:cutoff]
    scaled, _ = adapters.run_obp_configured([8 * value for value in OBP_ITEMS], 80.0,
                                            scoring([]), config=config)
    assert scaled == observed


@pytest.mark.parametrize(("profile", "space", "expression"), [
    ("full_complementary", "anyfit",
     "np.where(exact, 3.0, -after_norm + 0.35 * match_tight_after + 0.15 * match_wide_after - 0.25 * surv_after)"),
    ("full_complementary", "open_aware",
     "np.where(exact, 3.0, -after_norm + 0.35 * match_tight_after + 0.15 * match_wide_after"
     " - 0.25 * surv_after - 0.5 * is_new_bin)"),
    ("residual_only", "anyfit", "-after_norm"),
    ("residual_only", "open_aware", "-after_norm - 0.5 * is_new_bin"),
])
def test_obp_neutral_probe_compiles_and_preserves_prefix_and_scale(profile, space, expression):
    config = validate_solver_config("obp", {
        "feature_profile": profile, "action_space": space, "guard_mode": "none",
    })
    program = neutral_probe_program("obp", config)
    assert program.splitlines()[-1] == f"    return {expression}"
    assert ("    exact = after_norm <= 1e-12" in program.splitlines()) == (profile == "full_complementary")
    assert callable(obp.compile_obp_v2_program(program, action_space=space))
    normalized = normalize_obp_program(program, space)
    assert callable(adapters.compile_configured_program("obp", config, normalized))

    def decisions(items, capacity):
        return adapters.run_obp_configured(items, capacity, config=config, program=normalized)[0]

    baseline = decisions(OBP_ITEMS, 10.0)
    assert decisions([value * 8 for value in OBP_ITEMS], 80.0) == baseline
    for cutoff in range(1, len(OBP_ITEMS)):
        changed = [*OBP_ITEMS[:cutoff], *([9.5] * (len(OBP_ITEMS) - cutoff))]
        assert decisions(changed, 10.0)[:cutoff] == baseline[:cutoff]


def _ledger(path, **changes):
    args = dict(run_id="ledger-test", stage=STAGE1, outer_cap=2, inner_cap=3, total_cap=5)
    return BilevelBudgetLedger(path, **(args | changes))


@pytest.mark.parametrize("stage,expected_total",
                         [(STAGE1, 5), (STAGE2, 4)])
def test_budget_caps_and_stranded_reservations(tmp_path, stage, expected_total):
    path = tmp_path / "requests.sqlite3"
    ledger = _ledger(path, stage=stage, total_cap=expected_total)
    with pytest.raises(ValueError, match="unknown bilevel budget purpose"):
        ledger.reserve(purpose="unknown")
    with pytest.raises(ValueError, match="unknown bilevel budget purpose"):
        ledger.reserve(purpose="outer_")
    dangling = ledger.reserve(purpose="outer_cold_start")
    second = ledger.reserve(purpose="outer_cold_start_retry")
    assert dangling is not None and second is not None
    assert ledger.reserve(purpose="outer_stagnation_intervention") is None
    ledger.mark_sent(second)
    ledger.finish(second, "response", response_text="ok", input_tokens=12)
    resumed = _ledger(path, stage=stage, total_cap=expected_total)
    assert resumed.reconcile_inflight() == 1
    assert resumed.reconcile_inflight() == 0
    assert resumed.get_attempt(second.index) == ("response", "ok")
    assert resumed.get_attempt(dangling.index) == ("unknown", None)
    assert resumed.reserve(purpose="outer_stagnation_intervention") is None
    for _ in range(expected_total - 2):
        slot = resumed.reserve(purpose="inner_evolve")
        assert slot is not None
        resumed.finish(slot, "failed")
    assert resumed.reserve(purpose="inner_repair") is None
    assert resumed.snapshot() == dict(
        stage=stage, outer_used=2, inner_used=expected_total - 2, total_used=expected_total,
        outer_cap=2, inner_cap=3, total_cap=expected_total, outer_remaining=0,
        inner_remaining=0, total_remaining=0,
    )
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("SELECT state FROM attempts WHERE slot_index=?", (dangling.index,)).fetchone() == (
            "unknown",
        )


@pytest.mark.parametrize("changes", [{"run_id": "changed"}, {"stage": STAGE2},
                                     {"outer_cap": 3, "inner_cap": 2}, {"inner_cap": 4, "total_cap": 6}])
def test_budget_resume_rejects_every_metadata_mismatch(tmp_path, changes):
    path = tmp_path / "requests.sqlite3"
    _ledger(path)
    with pytest.raises(ValueError, match="metadata mismatch"):
        _ledger(path, **changes)


def test_budget_concurrency_never_overspends_or_deadlocks(tmp_path):
    ledger = _ledger(tmp_path / "requests.sqlite3", stage=STAGE2, outer_cap=2, inner_cap=8, total_cap=8)

    def attempt(index):
        purpose = "outer_stagnation_intervention" if index % 2 else "inner_evolve"
        slot = ledger.reserve(purpose=purpose)
        if slot:
            ledger.mark_sent(slot)
            ledger.finish(slot, "response", response_text=str(index))
        return slot

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(32), timeout=40))
    allocated = [slot for slot in results if slot]
    assert len(allocated) == len({slot.index for slot in allocated}) == 8
    assert ledger.snapshot()["outer_used"] <= 2
    assert ledger.snapshot()["total_used"] == 8



def _read_response_digest(details, content):
    return json.loads(details)["response_sha256"] == hashlib.sha256(content.encode("utf-8")).hexdigest()


@pytest.mark.parametrize(("statuses", "last_attempt", "outer_remaining", "stagnation", "triggers"), [
    (["compile_error"] * 20, 0, 1, 0, False),
    (["runtime_error"] * 9, 0, 1, 0, False),
    (["runtime_error"] * 10, 1, 1, 0, False),
    (["runtime_error"] * 10, 0, 0, 0, False),
    (["runtime_error"] * 2 + ["nonfinite_score"] + ["ok"] * 7, 0, 1, 0, False),
    (["runtime_error"] * 2 + ["nonfinite_score"] * 2 + ["ok"] * 6, 0, 1, 0, True),
    (["ok"] * 20, 0, 1, 20, True),
])
def test_intervention_waits_for_cooldown_and_uses_semantic_errors(
    statuses, last_attempt, outer_remaining, stagnation, triggers,
):
    config = champion_config("cvrp").to_dict()
    requested, applied = [], []

    def request(purpose, _prompt):
        requested.append(purpose)
        return {"attempt": 21}

    search = SimpleNamespace(
        task="cvrp", catalog=[], ledger=SimpleNamespace(snapshot=lambda: {"outer_remaining": outer_remaining}),
        state={"history": [{"status": status} for status in statuses], "last_intervention_attempt": last_attempt,
               "active_config": config, "activated_card_ids": []},
        _best=lambda: {"dev_metrics": {"score": 10.0}},
        kb=SimpleNamespace(search_boundary_cards=lambda *_: []),
        _request=request, _intervention_result=applied.append,
    )
    assert outer._Search._intervention(search, {"stagnation_window_length": stagnation}) is triggers
    assert requested == (["outer_stagnation_intervention"] if triggers else [])
    assert applied == ([{"attempt": 21}] if triggers else [])


@pytest.mark.parametrize(("changes", "deficit", "probe_score", "active_cards", "accepted"), [
    ({"guard_mode": "relaxed_guard"}, 0.0, 10.0, ["shift"], False),
    ({"guard_mode": "tight_guard"}, 0.0, 10.0, ["opening"], False),
    ({"guard_mode": "relaxed_guard"}, 1.0, 10.0, ["shift"], True),
    ({"guard_mode": "tight_guard"}, 1.0, 10.0, ["opening"], True),
    ({"guard_mode": "tight_guard"}, 1.0, 10.0, ["unrelated"], False),
    ({"guard_mode": "tight_guard"}, 1.0, 10.0, [], False),
    ({"guard_mode": "tight_guard", "feature_profile": "residual_only"}, 1.0, 10.0, ["shift"], False),
    ({"guard_mode": "tight_guard", "action_space": "open_aware"}, 1.0, 10.0, ["shift"], False),
    ({"guard_mode": "tight_guard"}, 1.0, 11.0, ["shift"], False),
    ({"feature_profile": "residual_only"}, 0.0, 9.0, [], True),
])
def test_obp_guard_switch_requires_regression_and_active_safety_card(changes, deficit, probe_score, active_cards, accepted):
    config = validate_solver_config("obp", {
        "feature_profile": "full_complementary", "action_space": "anyfit", "guard_mode": "none",
    })
    proposal = validate_solver_config("obp", {**config.slots, **changes})
    metrics = {"score": 10.0, "max_over_bf_deficit": deficit}
    _assert_obp_switch(config, proposal, metrics, {**metrics, "score": probe_score}, active_cards, accepted)


@pytest.mark.parametrize(("best_fit_score", "profile", "opening_profile", "accepted"), [
    (10.0, "full_complementary", "full_complementary", True),
    (9.0, "full_complementary", "full_complementary", True),
    (11.0, "full_complementary", "full_complementary", False),
    (None, "full_complementary", "full_complementary", False),
    (10.0, "residual_only", "residual_only", False),
    (10.0, "full_complementary", "residual_only", False),
])
def test_obp_opening_unlock_requires_full_complementary_and_no_gain_vs_best_fit(
    best_fit_score, profile, opening_profile, accepted,
):
    config = validate_solver_config("obp", {
        "feature_profile": profile, "action_space": "anyfit", "guard_mode": "none",
    })
    proposal = validate_solver_config("obp", {
        **config.slots, "action_space": "open_aware", "feature_profile": opening_profile,
    })
    metrics = {"score": 10.0}
    if best_fit_score is not None:
        metrics["best_fit_score"] = best_fit_score
    _assert_obp_switch(config, proposal, metrics, dict(metrics), [], accepted)


@pytest.mark.parametrize(("best_fit_score", "guard", "accepted"), [
    (10.0, "none", True),
    (9.0, "relaxed_guard", True),
    (10.0, "tight_guard", False),
    (11.0, "none", False),
    (None, "none", False),
])
def test_obp_feature_upgrade_requires_no_gain_vs_best_fit_and_allows_relaxed_guard(best_fit_score, guard, accepted):
    config = validate_solver_config("obp", {
        "feature_profile": "residual_only", "action_space": "anyfit", "guard_mode": "none",
    })
    proposal = validate_solver_config("obp", {
        **config.slots, "action_space": "open_aware", "feature_profile": "full_complementary", "guard_mode": guard,
    })
    metrics = {"score": 10.0}
    if best_fit_score is not None:
        metrics["best_fit_score"] = best_fit_score
    _assert_obp_switch(config, proposal, metrics, dict(metrics), [], accepted)


def _assert_obp_switch(config, proposal, incumbent_metrics, probe_metrics, active_cards, accepted):
    incumbent = {"solver_config": config.to_dict(), "program": neutral_probe_program("obp", config),
                 "dev_metrics": incumbent_metrics}
    card_symptoms = {"shift": "distribution_shift_regression", "opening": "over_opening", "unrelated": "stagnation"}
    cards = {key: {"id": key, "failure_symptoms": [symptom]} for key, symptom in card_symptoms.items()}
    archived = []

    def archive(candidate, _program, metrics, _step, **_details):
        archived.append((candidate.config_id, metrics))

    search = object.__new__(outer._Search)
    search.task, search.cards, search.catalog = config.problem_family, cards, list(cards.values())
    search.state = {"active_config": config.to_dict(), "archive": [incumbent], "activated_card_ids": active_cards,
                    "events": [], "inner_evaluations": 10}
    search._evaluate = lambda *_: probe_metrics
    search._archive = archive

    search._switch(proposal.to_dict(), attempt=12)
    assert search.state["active_config"] == (proposal if accepted else config).to_dict()
    assert search.state["events"][-1]["event"] == ("config_switched" if accepted else "config_switch_rejected")
    assert archived == ([(proposal.config_id, probe_metrics)] if accepted else [])


def test_sh_round_prefers_full_features_then_proposal_order_for_exact_rank_ties():
    full = sorted((config for config in enumerate_legal_configs("obp")
                   if config.slots["feature_profile"] == "full_complementary"), key=lambda config: config.config_id)
    second, first, worse = full[:3]
    residual = validate_solver_config("obp", {**first.slots, "feature_profile": "residual_only"})
    proposals = [residual, worse, first, second]
    search = SimpleNamespace(
        task=first.problem_family,
        state={"proposals": [config.to_dict() for config in proposals], "sh": {"r1": []}},
        _evaluate=lambda config, _program, **_: {"score": 11 if config == worse else 10}, _save=lambda: None,
    )
    rows = outer._Search._sh_round(search, 1, reversed(proposals))
    assert [row["solver_config"]["config_id"] for row in rows] == [
        config.config_id for config in (first, second, residual, worse)
    ]


@pytest.mark.parametrize("profile", ["full_complementary", "residual_only"])
def test_obp_dev_reports_chosen_hook_input_means_without_changing_assignments(monkeypatch, profile):
    config = validate_solver_config("obp", {
        "feature_profile": profile, "action_space": "open_aware", "guard_mode": "none",
    })
    program = neutral_probe_program("obp", config)
    compiled = obp.compile_obp_v2_program(program, action_space="open_aware")
    original = adapters.run_obp_configured
    names = ("surv_after", "match_tight_after", "match_wide_after", "delta_comp_pot")
    observed = []
    passes = {}

    def reference_hook(*features):
        scores = compiled(*features)
        observed.append([features[i][np.argmax(scores)] for i in (4, 7, 8, 9)])
        return scores

    def check_run(items, capacity, hook, **options):
        assignments, meta = original(items, capacity, hook, **options)
        if capacity == 10.0:
            reference, _ = original(items, capacity, reference_hook, **options)
            assert assignments == reference
        passes[capacity] = hook
        return assignments, meta

    monkeypatch.setattr(adapters, "run_obp_configured", check_run)
    suite = [{"items": OBP_ITEMS, "capacity": 10.0}]
    metrics = adapters.evaluate_dev("obp", config, program, suite)
    assert set(passes) == {10.0, 80.0}
    assert passes[10.0] is not passes[80.0]
    assert metrics["scale_invariance_violations"] == 0
    actual = [metrics[f"chosen_{name}_mean"] for name in names]
    assert all(type(value) is float and math.isfinite(value) for value in actual)
    assert actual == pytest.approx(np.mean(observed, axis=0))
    if profile == "residual_only":
        assert actual == [0.0] * len(names)
    else:
        assert all(value != 0.0 for value in actual)


@pytest.mark.parametrize(("stream_count", "wide_items", "expected"), [
    (3, [1, 9], (-1.0, 2.0)),
    (3, [3, 7], (1.0, 0.0)),
    (1, [1, 9], (2.0, 0.0)),
])
def test_obp_dev_dispersion_uses_median_of_evaluated_normalized_streams(
    monkeypatch, stream_count, wide_items, expected,
):
    # The first stream's raw spread is smaller than the second's, while its
    # normalized spread is larger in the mixed-dispersion suite.
    streams = [
        {"instance_id": "a", "items": wide_items, "capacity": 10},
        {"instance_id": "b", "items": [30, 70], "capacity": 100},
        {"instance_id": "c", "items": [4, 4], "capacity": 10},
    ]
    # For the equal-dispersion case, give all streams identical normalized items.
    if wide_items == [3, 7]:
        streams[2]["items"] = [3, 7]
    outcomes = {"a": (5, 3), "b": (4, 5), "c": (3, 3)}

    def evaluate(case, _hook, _config, *, base_hook):
        bins_used, best_fit_bins = outcomes[case["instance_id"]]
        return bins_used, [], best_fit_bins, False

    monkeypatch.setattr(adapters, "_evaluate_obp", evaluate)
    config = champion_config("obp")
    metrics = adapters.evaluate_dev("obp", config, neutral_probe_program("obp", config), streams,
                                    stream_limit=stream_count)
    actual = (metrics["narrow_std_delta_vs_bf"], metrics["wide_std_delta_vs_bf"])
    assert all(type(value) is float and math.isfinite(value) for value in actual)
    assert actual == expected
    assert all(value == 0.0 for name, value in metrics.items() if name.startswith("chosen_"))


@pytest.mark.parametrize("task", TASKS)
def test_mock_cli_intervention_resume_and_config_bound_selection(tmp_path, monkeypatch, task):
    family = normalize_problem_family(task)
    case = {
        "cvrp": dict(CVRP_CASE, customer_coordinates=[[1, 0], [0, 1]], demands=[1, 1], k_vehicles=1),
        "tsp": TSP_CASE,
        "obp": {"instance_id": "synthetic-arrival", "items": [10, 10, 10], "capacity": 10},
    }[task]
    monkeypatch.setattr(outer, "load_dev_suite", lambda _: {"split": "dev", "instances": [case]})
    original_mock, original_replace, original_evaluate = outer._Search._mock, outer.os.replace, outer._Search._evaluate
    history_before_switch, activated_before_switch, checkpoint_commits = [], [], []

    def scripted_mock(search, purpose, attempt):
        if purpose == "outer_cold_start":
            return json.dumps({"solver_configs": [{"illegal": "config"}]})
        if purpose == "outer_cold_start_retry":
            proposal = json.loads(original_mock(search, purpose, attempt))
            legal = enumerate_legal_configs(task)
            proposal["solver_configs"] = [
                *[config.to_dict() for config in legal[:5]],
                legal[-1].to_dict(), legal[0].to_dict(), {"illegal": "config"},
            ]
            return json.dumps(proposal)
        if purpose == "outer_stagnation_intervention":
            statuses = [row["status"] for row in search.state["history"]]
            assert statuses == ["compile_error"] + ["runtime_error", "nonfinite_score"] * 4 + ["runtime_error"]
            history_before_switch.extend(search.state["archive"])
            activated_before_switch.extend(search.state["activated_card_ids"])
            alternative = next(row["solver_config"] for row in search.state["sh"]["r2"]
                               if row["solver_config"] != search.state["active_config"])
            card_id = next(card["id"] for card in search.catalog
                           if card["id"] not in search.state["activated_card_ids"])
            return json.dumps({"add_card_ids": [card_id, "invalid"],
                               "propose_config_switch": alternative, "restart_guidance": "test restart"})
        if not search.state["history"]:
            return "invalid generated source!"
        return original_mock(search, purpose, attempt)

    def scripted_evaluate(search, config, program, **kwargs):
        attempts = len(search.state["history"])
        if 1 <= attempts < 10:
            raise ValueError("mock runtime failure" if attempts % 2 else "nonfinite_score")
        if attempts == 10 and config.config_id != search.state["active_config"]["config_id"]:
            return {"score": search._best()["dev_metrics"]["score"] - 1}
        return original_evaluate(search, config, program, **kwargs)

    def replace_spy(source, destination):
        if Path(destination).name == "checkpoint_state.json":
            assert Path(source).parent == Path(destination).parent
            assert Path(source).suffix == ".tmp"
            commit = _read_json(Path(source))
            pending = commit["pending_call"]
            if pending and pending["status"] == "response":
                with sqlite3.connect(tmp_path / "budget.sqlite3") as connection:
                    status, details = connection.execute(
                        "SELECT state, details FROM attempts WHERE slot_index = ?", (pending["attempt"],)
                    ).fetchone()
                assert status == "response" and _read_response_digest(details, pending["content"])
            checkpoint_commits.append(commit)
        return original_replace(source, destination)

    monkeypatch.setattr(outer._Search, "_mock", scripted_mock)
    monkeypatch.setattr(outer._Search, "_evaluate", scripted_evaluate)
    monkeypatch.setattr(outer.os, "replace", replace_spy)
    argv = ["--task", task, "--stage", "stage1", "--seed", "82", "--output-dir", str(tmp_path),
            "--mock", "--outer-cap", "3", "--inner-cap", "11", "--eval-workers", "2"]
    assert runner.main(argv) == 0
    state_path = tmp_path / "checkpoint_state.json"
    state = _read_json(state_path)
    assert checkpoint_commits[-1] == state
    assert any(commit["pending_call"] and commit["pending_call"]["status"] == "response"
               for commit in checkpoint_commits)
    assert not list(tmp_path.glob("*.tmp"))
    assert state["budget"]["inner_used"] == 11 and state["budget"]["outer_used"] == 3
    assert state["sh"]["complete"] and state["sh"]["winner"]["evolvable"]
    assert len(state["sh"]["r1"]) == 6 and len(state["sh"]["r2"]) == (2 if task == "tsp" else 3)
    if task == "cvrp":
        assert any(not row["solver_config"]["evolvable"] for row in state["sh"]["r1"])
        assert all(row["solver_config"]["evolvable"] for row in state["sh"]["r2"])
    assert any(row["event"] == "outer_validation_repair" for row in state["events"])
    applied = [row["purpose"] for row in state["events"] if row["event"] == "request_applied"]
    assert applied[:2] == ["outer_cold_start", "outer_cold_start_retry"]
    assert "inner_evolve" in applied and "inner_repair" in applied
    assert applied.count("outer_stagnation_intervention") == 1
    assert any(row["event"] == "config_switched" for row in state["events"]), state["events"]
    assert state["active_config"] != state["sh"]["winner"]
    assert history_before_switch and all(entry in state["archive"] for entry in history_before_switch)
    assert len(state["activated_card_ids"]) == len(activated_before_switch) + 1
    assert "invalid" not in state["activated_card_ids"] and state["restart_guidance"] == "test restart"
    archive = state["archive"]
    assert len({(row["solver_config"]["config_id"], row["program"]) for row in archive}) == len(archive)
    assert state["search_complete"] is True
    assert state["archive_sha256"] == outer.archive_sha256(archive)
    assert all(commit["search_complete"] is False and commit["archive_sha256"] is None
               for commit in checkpoint_commits[:-1])
    assert state["snapshots"] == _read_json(tmp_path / "snapshots.json")
    assert set(state["snapshots"]) == {"3", "5", "11"}
    for milestone, snapshot in state["snapshots"].items():
        assert snapshot["budget"]["inner_used"] == int(milestone)
    events_path = tmp_path / "agent_artifacts" / "kb_events.jsonl"
    audit = _events(events_path)
    assert any(row["op"] == "search_boundary_cards" for row in audit)
    assert any(row.get("purpose") == "inner_prompt" and set(state["activated_card_ids"]) <= set(row["card_ids"])
               for row in audit)

    assert runner.main([*argv, "--resume"]) == 0
    assert _read_json(state_path) == state
    assert _events(events_path) == audit

    selected_suites, evaluated_configs = [], []
    configured_runner = f"run_{task}_configured"
    original = getattr(adapters, configured_runner)

    def select_loader(family_arg, suite_id):
        assert family_arg == family
        selected_suites.append(suite_id)
        assert suite_id == evaluation.SELECT_SUITES[family]
        return {"suite_id": suite_id, "split": "select",
                "instances": [case, dict(case, instance_id="second-case")]}

    def configured_spy(*args, **kwargs):
        evaluated_configs.append(kwargs["config"].config_id)
        return original(*args, **kwargs)

    monkeypatch.setattr(evaluation, "load_suite", select_loader)
    monkeypatch.setattr(adapters, configured_runner, configured_spy)
    assert evaluation.main(["--task", task, "--run-dir", str(tmp_path), "--phase", "select",
                            "--top-k", "2", "--eval-workers", "2", "--max-instances", "1"]) == 0
    selection = _read_json(tmp_path / "select_evaluation.json")
    assert selected_suites == [evaluation.SELECT_SUITES[family]]
    assert not (tmp_path / "final_evaluation.json").exists()
    assert selection["truncated"] and selection["instance_count"] == 1
    assert len(selection["candidates"]) == 2 and selection["champion"] == selection["candidates"][0]
    assert set(evaluated_configs) == {row["solver_config"]["config_id"] for row in selection["candidates"]}
    for candidate in selection["candidates"]:
        assert candidate["select_metrics"]["completed_count"] == 1
        assert any(row["program"] == candidate["program"] and row["solver_config"] == candidate["solver_config"]
                   for row in archive)


def test_mux_manifest_loads_multiple_seeds_and_tasks(tmp_path):
    path = tmp_path / "panes.json"
    assert runner.main(["--write-manifest", str(path), "--output-dir", str(tmp_path / "runs"),
                        "--stage", STAGE2, "--seed", "5", "--seed", "9", "--mock",
                        "--outer-cap", "2", "--total-cap", "5", "--eval-workers", "2"]) == 0
    panes = multi_task_mux._load_manifest(path)
    assert {pane["id"] for pane in panes} == {f"{task}_s{seed}" for task in TASKS for seed in (5, 9)}
    paths = set()
    for pane in panes:
        command = pane["command"]
        assert Path(command[1]).resolve() == ROOT / "tools" / "run_bilevel_v3.py"
        assert Path(pane["cwd"]) == ROOT
        assert "--mock" in command
        assert command[command.index("--stage") + 1] == STAGE2
        assert command[command.index("--outer-cap") + 1] == "2"
        assert command[command.index("--total-cap") + 1] == "5"
        assert command[command.index("--eval-workers") + 1] == "2"
        paths.add(Path(command[command.index("--output-dir") + 1]))
    assert len(paths) == 6 and all(path.parent == tmp_path / "runs" for path in paths)


def test_statistics_pair_instance_ids_use_seeded_bootstrap_and_adjust_wilcoxon():
    candidate = {f"i{i}": float(i) for i in range(1, 7)}
    improved = {f"i{i}": float(2 * i) for i in reversed(range(1, 7))}
    improved["baseline-only"] = 16.0
    result = evaluation.compare_baselines(candidate, {"strong": improved, "tie": candidate}, seed=11)
    strong = result["strong"]
    assert strong["seed"] == 11 and strong["bootstrap_resamples"] == 10_000
    assert strong["common_completed"]["count"] == 6
    assert strong["overall"]["baseline_completed"] == 7
    # Six untied negative differences give W=0, E[W]=10.5, Var[W]=22.75.
    p = math.erfc((10.5 - .5) / math.sqrt(2 * 22.75))
    assert strong["wilcoxon_signed_rank"]["p_two_sided"] == pytest.approx(p)
    assert strong["p_holm_wilcoxon"] == pytest.approx(2 * p)
    assert result["tie"]["p_holm_wilcoxon"] == 1.0
    assert strong["rel_gain_ci95_pct"] == pytest.approx([50.0, 50.0])


@pytest.mark.parametrize("task,case", [("cvrp", CVRP_CASE), ("tsp", TSP_CASE)])
def test_final_cli_uses_only_select_champions_and_keeps_seed_pairs_separate(tmp_path, monkeypatch, task, case):
    configs = enumerate_legal_configs(task)
    run_dirs = []
    for seed in (17, 29):
        run_dir = tmp_path / f"seed-{seed}"
        run_dir.mkdir()
        run_dirs.append(str(run_dir))
        archive = [{"solver_config": config.to_dict(), "program": neutral_probe_program(task, config),
                    "dev_metrics": {"score": score}} for score, config in enumerate(configs[:2])]
        (run_dir / "checkpoint_state.json").write_text(json.dumps({
            "identity": {"task": task, "seed": seed}, "archive": archive,
            "search_complete": True, "archive_sha256": outer.archive_sha256(archive), "pending_call": None,
        }), encoding="utf-8")

    final_suite = "synthetic-final"
    monkeypatch.setitem(evaluation.FINAL_SUITES, task, (final_suite,))
    select_suite = evaluation.SELECT_SUITES[task]
    fleet_mode = "free_fleet" if task == "cvrp" else None
    calls = []
    original = evaluation.evaluate_candidate

    def load_suite(task_arg, suite_id):
        assert task_arg == task and suite_id in {select_suite, final_suite}
        return {"suite_id": suite_id, "split": "select" if suite_id == select_suite else "heldout",
                "fleet_mode": fleet_mode, "instances": [case, dict(case, instance_id="second-case")]}

    def baseline_data(task_arg, suite_id, suite):
        assert task_arg == task and suite_id == final_suite
        return ({"fixed": {row["instance_id"]: 10.0 for row in suite["instances"]}},
                {"fixed": fleet_mode}, 1, {"evaluator_seed": 20261124})

    def spy(task, candidate, suite, cases, **kwargs):
        calls.append((suite["suite_id"], kwargs["seed"], candidate["solver_config"]["config_id"]))
        return original(task, candidate, suite, cases, **kwargs)

    monkeypatch.setattr(evaluation, "load_suite", load_suite)
    monkeypatch.setattr(evaluation, "_baseline_data", baseline_data)
    monkeypatch.setattr(evaluation, "evaluate_candidate", spy)
    output = tmp_path / "seed-reports.json"
    argv = ["--task", task, "--run-dir", *run_dirs, "--top-k", "2", "--eval-workers", "2",
            "--output-json", str(output)]
    assert evaluation.main([*argv, "--phase", "all"]) == 0
    assert [suite_id for suite_id, _, _ in calls] == [select_suite] * 4 + [final_suite] * 2
    reports = _read_json(output)["runs"]
    assert [row["report"]["seed"] for row in reports] == [17, 29]
    for row in reports:
        report = row["report"]
        run_dir = Path(row["run_dir"])
        selected = _read_json(run_dir / "select_evaluation.json")
        assert report["champion"] == selected["champion"]
        assert _read_json(run_dir / "final_evaluation.json") == report
        comparison = report["suites"][final_suite]["protocols"][fleet_mode or "registered"]["comparisons"]["fixed"]
        assert comparison["seed"] == report["seed"] and comparison["common_completed"]["count"] == 2
        assert (final_suite, 20261124, selected["champion"]["solver_config"]["config_id"]) in calls
    calls.clear()
    assert evaluation.main([*argv, "--phase", "final"]) == 0
    assert [suite_id for suite_id, _, _ in calls] == [final_suite] * 2


def _write_completed_archive(run_dir, task, configs):
    archive = [{"solver_config": config.to_dict(), "program": neutral_probe_program(task, config),
                "dev_metrics": {"score": score}} for score, config in enumerate(configs)]
    checkpoint = run_dir / "checkpoint_state.json"
    state = {"identity": {"task": task, "seed": 42}, "archive": archive,
             "search_complete": True, "archive_sha256": outer.archive_sha256(archive)}
    checkpoint.write_text(json.dumps(state), encoding="utf-8")
    return checkpoint, state


def test_evaluate_candidate_process_pool_matches_serial(monkeypatch):
    task = "tsp"
    config = champion_config(task)
    candidate = {"solver_config": config.to_dict(), "program": neutral_probe_program(task, config)}
    cases = [dict(TSP_CASE, instance_id=f"cycle-{i}", coordinates=[[x, x * x] for x in range(size)])
             for i, size in enumerate((3, 5, 4, 3, 4, 5, 3, 4))]
    suite = {"suite_id": "synthetic-cycles"}
    options = {"seed": 17, "iterations": 100}
    serial = evaluation.evaluate_candidate(task, candidate, suite, cases, eval_workers=1, **options)
    real_executor = evaluation.ProcessPoolExecutor
    worker_counts = []

    def make_executor(*, max_workers):
        worker_counts.append(max_workers)
        return real_executor(max_workers=max_workers)

    monkeypatch.setattr(evaluation, "ProcessPoolExecutor", make_executor)
    parallel = evaluation.evaluate_candidate(task, candidate, suite, cases, eval_workers=2, **options)
    assert worker_counts == [2]
    assert all(row["status"] == "completed" for row in serial["rows"])
    assert parallel == serial


@pytest.mark.parametrize(("task", "case"), [("cvrp", CVRP_CASE), ("tsp", TSP_CASE)])
def test_select_champion_shares_one_process_pool_and_matches_serial_report(tmp_path, monkeypatch, task, case):
    configs = [config for config in enumerate_legal_configs(task) if config.evolvable][:2]
    serial_dir, parallel_dir = tmp_path / "serial", tmp_path / "parallel"
    for run_dir in (serial_dir, parallel_dir):
        run_dir.mkdir()
        _write_completed_archive(run_dir, task, configs)

    suite = {
        "suite_id": evaluation.SELECT_SUITES[task],
        "split": "select",
        "instances": [dict(case, instance_id=f"case-{i}") for i in range(8)],
    }
    monkeypatch.setattr(evaluation, "load_suite", lambda task, suite_id: suite)
    real_executor = evaluation.ProcessPoolExecutor
    real_evaluate = evaluation.evaluate_candidate
    created_pools, candidate_pools = [], []

    def make_executor(*, max_workers):
        assert max_workers == 2
        pool = real_executor(max_workers=max_workers)
        created_pools.append(pool)
        return pool

    def record_pool(*args, **kwargs):
        candidate_pools.append(kwargs["pool"])
        return real_evaluate(*args, **kwargs)

    monkeypatch.setattr(evaluation, "ProcessPoolExecutor", make_executor)
    monkeypatch.setattr(evaluation, "evaluate_candidate", record_pool)
    serial = evaluation.select_champion(task, serial_dir, eval_workers=1)
    assert candidate_pools == [None, None]
    assert not created_pools
    candidate_pools.clear()
    parallel = evaluation.select_champion(task, parallel_dir, eval_workers=2)
    assert len(created_pools) == 1
    assert candidate_pools == created_pools * 2
    assert parallel == serial
    assert (parallel_dir / "select_evaluation.json").read_bytes() == (serial_dir / "select_evaluation.json").read_bytes()


def test_select_defaults_to_all_archive_binds_digests_and_is_write_once(tmp_path, monkeypatch):
    task = "tsp"
    configs = enumerate_legal_configs(task)[:6]
    checkpoint, state = _write_completed_archive(tmp_path, task, configs)
    suite = {"suite_id": evaluation.SELECT_SUITES[task], "split": "select", "instances": [TSP_CASE]}
    loads = []

    def load_suite(task_arg, suite_id):
        assert task_arg == task and suite_id == suite["suite_id"]
        loads.append(suite_id)
        return suite

    monkeypatch.setattr(evaluation, "load_suite", load_suite)
    monkeypatch.setattr(evaluation, "evaluate_candidate", lambda *a, **kw: {"completed_count": 1, "score": 2.0})
    argv = ["--task", task, "--run-dir", str(tmp_path)]
    assert evaluation.main(argv) == 0
    path = tmp_path / "select_evaluation.json"
    saved = path.read_bytes()
    report = _read_json(path)
    assert report["top_k"] is None
    assert {row["solver_config"]["config_id"] for row in report["candidates"]} == {
        config.config_id for config in configs
    }
    assert report["archive_sha256"] == state["archive_sha256"]
    encoded_suite = json.dumps(suite, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert report["select_suite_sha256"] == hashlib.sha256(encoded_suite).hexdigest()
    with pytest.raises(FileExistsError):
        evaluation.main(argv)
    assert path.read_bytes() == saved and loads == [suite["suite_id"]]
    with pytest.raises(SystemExit) as error:
        evaluation.main([*argv, "--overwrite-select"])
    assert error.value.code == 2 and path.read_bytes() == saved

    assert evaluation._read_selection(task, tmp_path) == report
    suite["instances"] = [dict(TSP_CASE, instance_id="changed-after-selection")]
    with pytest.raises(ValueError, match="selection_suite_changed"):
        evaluation._read_selection(task, tmp_path)
    suite["instances"] = [TSP_CASE]

    with pytest.raises(ValueError, match="run_search_incomplete"):
        checkpoint.write_text(json.dumps(state | {"search_complete": False}), encoding="utf-8")
        evaluation._read_selection(task, tmp_path)
    with pytest.raises(ValueError, match="archive_sha256_mismatch"):
        checkpoint.write_text(json.dumps(state | {"archive_sha256": "0" * 64}), encoding="utf-8")
        evaluation._read_selection(task, tmp_path)

    state["archive"][0]["dev_metrics"]["score"] = 0.25
    state["archive_sha256"] = outer.archive_sha256(state["archive"])
    checkpoint.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(ValueError, match="selection_archive_changed"):
        evaluation.evaluate_final(task, tmp_path, eval_workers=1)


@pytest.mark.parametrize("scaled_assignments,expected_passed", [([0, 1], 1), ([0, 0], 0)])
def test_final_obp_checks_scaled_validity_and_pairs_only_base_bins(
    tmp_path, monkeypatch, scaled_assignments, expected_passed,
):
    task = "online_bin_packing"
    config = champion_config(task)
    _write_completed_archive(tmp_path, task, [config])
    suite_id = evaluation._BPPLIB_SUITE
    select_id = evaluation.SELECT_SUITES[task]
    case = {"instance_id": "packing", "items": [6, 6], "capacity": 10}
    monkeypatch.setitem(evaluation.FINAL_SUITES, task, (suite_id,))
    monkeypatch.setattr(evaluation, "load_suite", lambda task, name: {
        "suite_id": name, "split": "select" if name == select_id else "heldout",
        "instances": [case],
    })
    monkeypatch.setattr(evaluation, "_baseline_data", lambda *args: ({"fixed": {"packing": 2}}, {}, None, {}))
    original_verify = evaluation.verify_obp_v2
    verification = []

    def verify(items, capacity, assignments, **kwargs):
        verification.append((tuple(items), capacity, assignments))
        return original_verify(items, capacity, assignments, **kwargs)

    def run(items, capacity, hook, *, config):
        return ([0, 1] if capacity == 10 else scaled_assignments), {"action_space": config.slots["action_space"]}

    monkeypatch.setattr(adapters, "run_obp_configured", run)
    monkeypatch.setattr(evaluation, "verify_obp_v2", verify)
    selection = evaluation.select_champion(task, tmp_path, eval_workers=1)
    verification.clear()
    report = evaluation.evaluate_final(task, tmp_path, selection, eval_workers=1)
    assert verification == [((6, 6), 10, [0, 1]), ((48, 48), 80, scaled_assignments)]
    suite = report["suites"][suite_id]
    assert suite["scale_invariance"] == {
        "scale_invariance_passed": expected_passed,
        "scale_invariance_total": 1,
        "scale_invariance_ok": bool(expected_passed),
    }
    paired = suite["protocols"]["registered"]["comparisons"]["fixed"]["common_completed"]
    assert paired == {"count": 1, "candidate_total": 2.0, "baseline_total": 2.0}


def test_budget_protocol_ceilings_and_stage_cap_constraints(tmp_path):
    with pytest.raises(ValueError, match="protocol ceiling"):
        BilevelBudgetLedger(tmp_path / "s1.sqlite3", run_id="r", stage=STAGE1, outer_cap=6, inner_cap=10)
    with pytest.raises(ValueError, match="protocol ceiling"):
        BilevelBudgetLedger(tmp_path / "s2.sqlite3", run_id="r", stage=STAGE2, outer_cap=4, total_cap=10)
    with pytest.raises(ValueError, match="stage1 total_cap"):
        BilevelBudgetLedger(tmp_path / "s1t.sqlite3", run_id="r", stage=STAGE1,
                            outer_cap=2, inner_cap=5, total_cap=10)
    with pytest.raises(ValueError, match="stage2 outer_cap and inner_cap"):
        BilevelBudgetLedger(tmp_path / "s2i.sqlite3", run_id="r", stage=STAGE2,
                            outer_cap=2, inner_cap=9, total_cap=8)
    ledger = BilevelBudgetLedger(tmp_path / "s2ok.sqlite3", run_id="r", stage=STAGE2,
                                 outer_cap=3, inner_cap=2, total_cap=5)
    for _ in range(2):
        slot = ledger.reserve(purpose="inner_evolve")
        assert slot is not None
        ledger.mark_sent(slot)
        ledger.finish(slot, "ok")
    assert ledger.snapshot()["inner_remaining"] == 0
    assert ledger.reserve(purpose="inner_evolve") is None


def test_registered_tsp_dev_search_suite_passes_entrypoint_validation(tmp_path, monkeypatch):
    def report_suite(search, _restore):
        assert search.suite["instances"]
        return search.suite["suite_role"]

    monkeypatch.setattr(outer._Search, "run", report_suite)
    assert outer.run_bilevel_v3("tsp", tmp_path, mock=True) == "dev_search"


def test_paid_run_rejects_custom_dev_suite(tmp_path):
    with pytest.raises(ValueError, match="paid_run_requires_registered_dev_suite"):
        outer.run_bilevel_v3(
            "tsp", tmp_path / "paid", mock=False, api_key="dummy",
            dev_suite={"split": "dev", "instances": [TSP_CASE]},
        )


def _slow_eval(*_args, **_kwargs):
    import time as _time
    _time.sleep(5.0)
    return {"score": 1.0}


def test_cvrp_loop_free_ast_and_killable_eval_timeout():
    from agent_skill_loop.bilevel_v3.evaluation_worker import DevEvaluationWorker, EvaluationTimeout

    valid_cvrp = neutral_probe_program("cvrp", champion_config("cvrp"))
    loop_prog = valid_cvrp.replace(":\n    return ", ":\n    for _ in range(2):\n        pass\n    return ", 1)
    with pytest.raises(ValueError, match="expected_local_assignment"):
        outer._normalize_program("cvrp", loop_prog)

    bad_sig_prog = valid_cvrp.replace("def score_ruin_nodes(", "def score_ruin_nodes(extra, ", 1)
    with pytest.raises(ValueError, match="invalid_cvrp_hook_signature"):
        outer._normalize_program("cvrp", bad_sig_prog)

    config = champion_config("tsp")
    with DevEvaluationWorker("tsp", {"split": "dev", "instances": [TSP_CASE]}, 0.3, _slow_eval) as worker:
        with pytest.raises(EvaluationTimeout):
            worker.evaluate(config, neutral_probe_program("tsp", config))


def test_cvrp_normalization_strips_only_safe_leading_preamble():
    valid = neutral_probe_program("cvrp", champion_config("cvrp"))
    canonical = outer._normalize_program("cvrp", valid)
    preamble = '"""Score both hooks."""\nimport numpy as np\nimport numpy\nimport math\n'
    assert outer._normalize_program("cvrp", preamble + valid) == canonical
    for unsafe in ("import os", "from math import sin", "import math as m", "import numpy.linalg"):
        with pytest.raises(ValueError):
            outer._normalize_program("cvrp", unsafe + "\n" + valid)
    with pytest.raises(ValueError):
        outer._normalize_program("cvrp", valid + "\nimport math\n")


@pytest.mark.parametrize("content", [42, " \t\n", "\ud800"], ids=["non-string", "blank", "surrogate"])
def test_live_reply_rejects_invalid_content(monkeypatch, content):
    from agent_skill_loop.client import ProviderFailure
    import tools.run_quality_evolution as rqe

    body = json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
    monkeypatch.setattr(rqe, "http_post_with_deadline", lambda *args: (200, body))
    with pytest.raises(ProviderFailure) as error:
        outer._live_reply("prompt", 1, "key", {})
    assert error.value.error_code == "invalid_provider_envelope"
    assert error.value.status == 200
    assert str(error.value.__cause__) == "invalid_provider_content"


def _cvrp_search(run_dir, ledger, reply, evaluate):
    task = "cvrp"
    return outer._Search(
        task, {"split": "dev", "instances": [CVRP_CASE]}, run_dir, ledger,
        SimpleNamespace(list_card_catalog=lambda _: []), {"task": task, "seed": 1},
        1, reply, None, eval_worker=SimpleNamespace(evaluate=evaluate),
    )


def test_frozen_suite_candidate_is_recoverable_across_requests_and_resume(tmp_path):
    protected_ids = (
        "cvrp_select_multiscale_64", "cvrp_final_accept_120", "cvrp_hard_large_60",
        "tsp_quality_independent_72", "obp_stream_independent_60",
    )
    for suite_id in protected_ids:
        assert outer.contains_frozen_name(suite_id)
        assert outer.contains_frozen_name(suite_id.upper().replace("_", "-"))

    config = champion_config("cvrp")
    valid = neutral_probe_program("cvrp", config)
    frozen = valid.replace("\n    return ", "\n    cvrp_select_multiscale_64 = 0\n    return ", 1)
    evaluations = []

    def evaluate(_config, program, **_kwargs):
        evaluations.append(program)
        return {"score": 1.0}

    path = tmp_path / "budget.sqlite3"
    search = _cvrp_search(tmp_path, _ledger(path), lambda *_: frozen, evaluate)
    search.state["active_config"] = config.to_dict()
    search._inner_result(search._request("inner_evolve", search._inner_prompt({})))
    assert search.state["archive"] == [] and evaluations == []
    [failure] = search.state["history"]
    assert failure["status"] == "compile_error"
    assert failure["repair_context"]["error_message"] == "frozen_name_in_program"
    assert failure["repair_context"]["program"] == "[filtered]"

    resumed = _cvrp_search(tmp_path, _ledger(path), lambda *_: valid, evaluate)
    resumed._restore()
    resumed._inner_result(resumed._request("inner_repair", resumed._inner_prompt({})))
    assert resumed.state["history"][-1]["status"] == "ok"
    assert len(resumed.state["archive"]) == len(evaluations) == 1


def test_resume_replays_reply_committed_before_checkpoint_save(tmp_path, monkeypatch):
    config = champion_config("cvrp")
    program = neutral_probe_program("cvrp", config)
    path = tmp_path / "budget.sqlite3"
    ledger = _ledger(path, inner_cap=1, total_cap=3)
    def evaluate(*_args, **_kwargs):
        return {"score": 1.0}

    search = _cvrp_search(tmp_path, ledger, lambda *_: program, evaluate)
    search.state.update(active_config=config.to_dict(), cold_start_complete=True)
    search.state["sh"]["complete"] = True
    finish = ledger.finish

    def crash_after_commit(*args, **kwargs):
        finish(*args, **kwargs)
        raise RuntimeError("simulated crash after SQLite commit")

    monkeypatch.setattr(ledger, "finish", crash_after_commit)
    with pytest.raises(RuntimeError, match="simulated crash"):
        search._request("inner_evolve", "draft a candidate")
    pending = _read_json(search.checkpoint)["pending_call"]
    assert pending["status"] == "inflight" and pending["attempt"] is None
    assert ledger.latest_attempt_after(pending["before"]) == (1, "response", program)

    def unexpected_reply(*_args):
        pytest.fail("resume spent an extra provider call")

    reopened = _ledger(path, inner_cap=1, total_cap=3)
    resumed = _cvrp_search(tmp_path, reopened, unexpected_reply, evaluate)
    state = resumed.run(resume=True)
    assert state["search_complete"] and state["pending_call"] is None
    assert state["budget"]["total_used"] == 1
    assert reopened.get_attempt(1) == ("response", program)
    [result] = state["history"]
    assert result["attempt"] == 1 and result["status"] == "ok"
    [candidate] = state["archive"]
    assert candidate["program"] == outer._normalize_program("cvrp", program)


def test_outer_json_extraction_envelope_leakage_and_source_only_dedup(tmp_path, monkeypatch):
    from agent_skill_loop.client import ProviderFailure
    import tools.run_quality_evolution as rqe

    wrapped = 'Here is the plan:\n```json\n{"add_card_ids": ["a"], "restart_guidance": "ok"}\n```\nDone.'
    assert outer._json_reply(wrapped) == {"add_card_ids": ["a"], "restart_guidance": "ok"}
    with pytest.raises(ValueError, match="expected_one_outer_json_object"):
        outer._json_reply('{"a": 1} and {"b": 2}')

    monkeypatch.setattr(rqe, "http_post_with_deadline", lambda *a, **kw: (200, b"[1, 2, 3]"))
    with pytest.raises(ProviderFailure) as exc_info:
        outer._live_reply("prompt", 1, "key", {})
    assert exc_info.value.error_code == "invalid_provider_envelope"

    # Build a minimal _Search to test prompt semantics, elite source, repair context, leakage filter,
    # source-only dedup, and dual-probe _switch.
    task = "online_bin_packing"
    suite = {"split": "dev", "instances": [{"instance_id": "s1", "items": [4, 6, 5], "capacity": 10}]}
    kb = KbAdapter(tmp_path)
    ledger = BilevelBudgetLedger(tmp_path / "b.sqlite3", run_id="r", stage=STAGE1, outer_cap=3, inner_cap=5)
    calls = []

    class _StubWorker:
        def evaluate(self, config, program, **_kwargs):
            calls.append((config.config_id, program))
            # Make neutral probe outperform incumbent on switch target.
            score = 2.0 if "match_tight_after" in program.split("return", 1)[1] else 5.0
            return {"score": score, "behavioral_fingerprint": "tied-fp"}

    search = outer._Search(task, suite, tmp_path, ledger, kb, {"task": task, "seed": 1},
                           1, None, None, eval_worker=_StubWorker())
    cfg_anyfit = SolverConfig.from_dict({
        "problem_family": task,
        "slots": {"action_space": "anyfit", "guard_mode": "none", "feature_profile": "residual_only"},
        "evolvable": True,
    })
    cfg_open = SolverConfig.from_dict({
        "problem_family": task,
        "slots": {"action_space": "open_aware", "guard_mode": "none", "feature_profile": "full_complementary"},
        "evolvable": True,
    })
    search.state["active_config"] = cfg_anyfit.to_dict()
    p1 = neutral_probe_program(task, cfg_anyfit)
    p2 = p1.replace("-after_norm", "-after_norm * 1.01")
    assert search._archive(cfg_anyfit, p1, {"score": 4.0, "behavioral_fingerprint": "same"}, 1, source="sh") == "ok"
    assert search._archive(cfg_anyfit, p2, {"score": 4.0, "behavioral_fingerprint": "same"}, 2, source="evolve") == "ok"
    assert search._archive(cfg_anyfit, p2, {"score": 4.0, "behavioral_fingerprint": "same"}, 3, source="evolve") == "duplicate_source"
    assert len(search.state["archive"]) == 2

    search.state["history"].append({
        "attempt": 1, "status": "compile_error",
        "repair_context": {"error_type": "SyntaxError", "error_message": "bad syntax", "program": "def bad("},
    })
    prompt = search._inner_prompt({"stagnation_window_length": 0})
    assert "Higher score = preferred" in prompt
    assert "masked to read-only zero arrays" in prompt
    assert "elite_parents" in prompt and "-after_norm" in prompt
    assert "evolution_directive" in prompt and "repair_context" in prompt and "bad syntax" in prompt

    # Leakage filter on restart_guidance and outbound prompt.
    search._intervention_result({
        "purpose": "outer_stagnation_intervention", "attempt": 1, "status": "response",
        "content": json.dumps({"restart_guidance": "Tune on CVRPLIB Set X"}),
    })
    assert search.state["restart_guidance"] == ""
    assert any(e["event"] == "leakage_filtered" for e in search.state["events"])
    with pytest.raises(ValueError, match="frozen_name_in_outbound_prompt"):
        search._request("inner_evolve", "Try solving TSPLIB directly")

    # Dual-probe _switch evaluates both incumbent and neutral probe, picking better neutral probe.
    calls.clear()
    search._switch(cfg_open.to_dict(), attempt=2)
    assert len(calls) == 2
    assert search.state["active_config"]["config_id"] == cfg_open.config_id
    switch_events = [e for e in search.state["events"] if e["event"] == "config_switched"]
    assert switch_events and switch_events[-1]["winning_probe"] == "neutral"
