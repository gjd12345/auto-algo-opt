import ast
import json
import math

from agent_skill_loop.interface_design import _tsp_v2_kernels as kernels
from agent_skill_loop.interface_design.tsp_v2 import (
    ALPHA_FEATURES,
    CLASSIC_TSP_V2_PROGRAM,
    NATIVE_FEATURES,
    NATIVE_RAW_TSP_SEED,
    TSP_NATIVE_RAW_TEMPLATE_KEY,
    TSP_V2_TEMPLATE_KEY,
)
from tools import eval_tsp_v2, run_tsp_v2_evolution as evolution


NATIVE_METHODS = ("native_eoh_tsp", "native_eohs_tsp", "native_reevo_tsp")
UPGRADED_METHODS = ("ours_v2_no_math_tsp", "ours_v2_math_tsp", "ours_v2_bilevel_racing_tsp")
SEED = 20261124


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _signature(code):
    function = next(node for node in ast.parse(code).body if isinstance(node, ast.FunctionDef))
    return tuple(argument.arg for argument in function.args.args)


def test_mock_evolution_selection_and_v2_evaluation(tmp_path, monkeypatch):
    assert set(evolution.METHODS) == set(NATIVE_METHODS + UPGRADED_METHODS)
    assert (evolution.DEV_SUITE, evolution.SELECT_SUITE) == ("tsp_m31_dev_36", "tsp_m31_select_36")
    evaluator = evolution.TspSuiteEvaluator(evolution.DEV_SUITE, workers=1)

    def forbidden(*args, **kwargs):
        raise AssertionError("native peer invoked the alpha engine")

    def evolve(method):
        return evolution.run_tsp_evolution(
            method, SEED, "mock", tmp_path, request_cap=5, eval_workers=1, evaluator=evaluator,
        )

    with monkeypatch.context() as native_only:
        native_only.setattr(kernels, "compute_held_karp_alpha_graph", forbidden)
        native_only.setattr(kernels, "local_search", forbidden)
        runs = {method: evolve(method) for method in NATIVE_METHODS}
    runs.update({method: evolve(method) for method in UPGRADED_METHODS})

    for method, report in runs.items():
        is_native = method in NATIVE_METHODS
        assert tuple(report["template"]) == (TSP_NATIVE_RAW_TEMPLATE_KEY if is_native else TSP_V2_TEMPLATE_KEY)
        assert report["starting_program"] == (NATIVE_RAW_TSP_SEED if is_native else CLASSIC_TSP_V2_PROGRAM)
        assert report["status"] == "complete"
        assert report["dev_suite"] == evolution.DEV_SUITE
        assert report["dev_iterations"] == 4
        assert report["api_calls_used"] == 5
        assert report["live_api_calls"] == 0
        assert _signature(report["incumbent"]["program"]) == (NATIVE_FEATURES if is_native else ALPHA_FEATURES)
        cell_dir = tmp_path / "mock" / f"{method}_s{SEED}"
        assert (cell_dir / "requests.sqlite3").is_file()
        assert _read_json(cell_dir / "evolution.json")["status"] == "complete"

    portfolio = runs["native_eohs_tsp"]["portfolio_members"]
    assert sorted(member["iterations"] for member in portfolio) == [1, 1, 2]
    assert len({member["program"] for member in portfolio}) == 3
    for method in (*NATIVE_METHODS, "ours_v2_no_math_tsp"):
        assert all(not event.get("theorem_feedback") and not event.get("directed_restart") for event in runs[method]["events"])
    for method in ("ours_v2_math_tsp", "ours_v2_bilevel_racing_tsp"):
        assert "Theorem B2" in runs[method]["events"][0]["theorem_feedback"]

    racing = runs["ours_v2_bilevel_racing_tsp"]["racing"]
    assert racing["api_calls"] == 0
    assert racing["selected_mechanism"] == TSP_V2_TEMPLATE_KEY[0]
    assert set(racing["scorecard"]) == {"tsp_nn_2opt", TSP_NATIVE_RAW_TEMPLATE_KEY[0], TSP_V2_TEMPLATE_KEY[0]}
    assert all(row["api_calls"] == 0 for row in racing["scorecard"].values())

    assert evolution.main(["select", "--mode", "mock", "--output-dir", str(tmp_path), "--eval-workers", "1"]) == 0
    selection = _read_json(tmp_path / "selection.json")
    assert selection["suite"] == evolution.SELECT_SUITE
    assert selection["selection_iterations"] == 6
    assert set(selection["cells"]) == {f"{method}_s{SEED}" for method in evolution.METHODS}

    solvers_path = tmp_path / "solvers.json"
    roster = {entry["solver_id"]: entry for entry in _read_json(solvers_path)["solvers"]}
    expected_templates = {
        **{f"{method}_s{SEED}": TSP_NATIVE_RAW_TEMPLATE_KEY[0] for method in ("native_eoh_tsp", "native_reevo_tsp")},
        **{f"native_eohs_tsp_s{SEED}_m{i}": TSP_NATIVE_RAW_TEMPLATE_KEY[0] for i in range(1, 4)},
        **{f"{method}_s{SEED}": TSP_V2_TEMPLATE_KEY[0] for method in UPGRADED_METHODS},
    }
    assert {name: entry["template_id"] for name, entry in roster.items()} == expected_templates
    for name, entry in roster.items():
        expected_signature = NATIVE_FEATURES if expected_templates[name] == TSP_NATIVE_RAW_TEMPLATE_KEY[0] else ALPHA_FEATURES
        assert _signature(entry["hook_code"]) == expected_signature

    evaluation_path = tmp_path / "evaluation.json"
    assert eval_tsp_v2.main([
        "--suite", evolution.SELECT_SUITE, "--solvers-json", str(solvers_path), "--solvers", *roster,
        "--max-iterations", "2", "--workers", "1", "--out", str(evaluation_path),
    ]) == 0
    evaluation = _read_json(evaluation_path)
    assert evaluation["api_calls"] == 0
    suite = evaluation["suites"][evolution.SELECT_SUITE]
    assert suite["instance_count"] == 36
    for name, template in expected_templates.items():
        assert evaluation["solver_provenance"][name]["template_id"] == template
        assert math.isfinite(suite["solvers"][name]["total_tour_length"])
        for instance in suite["instances"]:
            diagnostics = instance["solvers"][name]["diagnostics"]
            if template == TSP_NATIVE_RAW_TEMPLATE_KEY[0]:
                assert diagnostics == {}
            else:
                assert "L_1T" in diagnostics


def test_live_manifest_enumerates_all_matched_cells(tmp_path):
    assert evolution.SEEDS == (20261124, 20261125, 20261126)
    panes = evolution.build_tsp_mux_manifest(tmp_path)["panes"]
    assert len(panes) == 18
    assert {pane["id"] for pane in panes} == {
        f"{method}_s{seed}" for seed in evolution.SEEDS for method in evolution.METHODS
    }
    for pane in panes:
        command = pane["command"]
        assert command[1].endswith("run_tsp_v2_evolution.py")
        method, seed = pane["id"].rsplit("_s", 1)
        for flag, expected in (
            ("--mode", "live"), ("--method", method), ("--seed", seed), ("--request-cap", "60"),
            ("--eval-workers", "4"), ("--output-dir", str(tmp_path.resolve())),
        ):
            assert command[command.index(flag) + 1] == expected
