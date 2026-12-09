import json

import numpy as np
import pytest

from tools import eval_cvrp_v2, run_cvrp_v2_evolution as evolution
from tools import run_quality_evolution


def test_mock_evolution_select_and_evaluate(tmp_path, monkeypatch):
    prompts = {}
    original_prompt = evolution._prompt

    def capture_prompt(method, *args):
        result = original_prompt(method, *args)
        prompts.setdefault(method, []).append(result[0])
        return result

    monkeypatch.setattr(evolution, "_prompt", capture_prompt)
    seed = evolution.SEEDS[0]
    with evolution.SuiteEvaluator(evolution.DEV_SUITE, 1) as evaluator:
        runs = {
            method: evolution.run_evolution(
                method, seed, "mock", tmp_path, evaluator=evaluator, eval_workers=1,
                request_cap=76 if method == "ours_v2_math_cvrp" else 5,
            )
            for method in evolution.METHODS
        }

    assert len(runs) == 6
    assert all(run["status"] == "complete" and run["live_api_calls"] == 0 for run in runs.values())
    assert all(run["dev_suite"] == "cvrp_v2_dev_30" and run["dev_iterations"] == 6
               and len(run["incumbent"]["dev_tour_vector"]) == 30 for run in runs.values())
    for method, run in runs.items():
        assert run["api_calls_used"] == run["request_cap"]
        assert (tmp_path / "mock" / f"{method}_s{seed}" / "requests.sqlite3").is_file()
    for method in evolution.NATIVE_METHODS:
        run = runs[method]
        assert run["template"] == evolution.NATIVE
        assert run["starting_program"] == evolution.CLASSIC_CW_PROGRAM
        assert run["racing"] is None and run["windows"] == []
        assert all("theorem_feedback" not in event for event in run["events"])
        for prompt in prompts[method]:
            assert "def score_merges(" in prompt
            for forbidden in ("sisr", "theorem", "detour", "shell", "score_ruin", "score_recreate"):
                assert forbidden not in prompt.lower()
        for program in run["frozen_solver"]["programs"]:
            tree = evolution.validate_program(program, evolution.NATIVE)
            assert [function.name for function in tree.body] == ["score_merges"]
    assert len(runs["native_eohs_cvrp"]["frozen_solver"]["programs"]) == 3
    assert {"reflect_short", "reflect_long"} <= {
        event["operator"] for event in runs["native_reevo_cvrp"]["events"]
    }

    for method in evolution.OURS_METHODS:
        assert runs[method]["starting_program"] == evolution.CLASSIC_SISR_V2_PROGRAM
        assert runs[method]["template"] == evolution.SISR_V2
    no_math = runs["ours_v2_no_math_cvrp"]
    assert no_math["windows"] == []
    assert all("theorem_feedback" not in event for event in no_math["events"])
    math_run = runs["ours_v2_math_cvrp"]
    for label in ("detour d", "angular detour", "shell excess s", "route slack", "scale m=n/K", "fleet utilization rho_Q"):
        assert label in math_run["events"][0]["theorem_feedback"]
    assert [row["api_calls"] for row in math_run["windows"]] == [25, 50, 75]
    assert sum(event["operator"] == "directed_restart" for event in math_run["events"]) == 1
    racing = runs["ours_v2_bilevel_racing_cvrp"]["racing"]
    assert racing["suite"] == evolution.DEV_SUITE
    assert racing["api_calls"] == 0
    assert racing["selected_mechanism"] == evolution.SISR_V2
    assert set(racing["scorecard"]) == {evolution.NATIVE, evolution.SISR_V1, evolution.SISR_V2}
    assert all(row["api_calls"] == 0 for row in racing["scorecard"].values())

    assert evolution.main(["select", "--output-dir", str(tmp_path), "--eval-workers", "1"]) == 0
    selection = json.loads((tmp_path / "selection.json").read_text(encoding="utf-8"))
    solvers_path = tmp_path / "solvers.json"
    roster = json.loads(solvers_path.read_text(encoding="utf-8"))
    assert selection["suite"] == "cvrp_v2_select_36"
    assert selection["selection_iterations"] == 10 and selection["api_calls"] == 0
    assert selection["n_instances"] == 36
    assert set(roster) == {f"{method}_s{seed}" for method in runs}
    for name, entry in roster.items():
        assert entry["kind"] == ("parallel_merge_static" if name.startswith("native_") else "single")
        cell = selection["cells"][name]
        assert cell["candidates"][cell["winner_index"]]["solver"] == entry

    eval_path = tmp_path / "eval.json"
    assert eval_cvrp_v2.main([
        "--suite", evolution.SELECT_SUITE, "--iters", "1", "--workers", "1",
        "--solvers-json", str(solvers_path), "--output", str(eval_path),
    ]) == 0
    suite = json.loads(eval_path.read_text(encoding="utf-8"))["suites"][evolution.SELECT_SUITE]
    assert all(suite["methods"][name]["feasible_count"] == 36 for name in roster)
    for name, entry in roster.items():
        first = suite["instances"][0]["results"][name]
        if entry["kind"] == "parallel_merge_static":
            assert first["iterations_completed"] == 0
            assert first["construction_passes"] == len(entry["programs"])
        else:
            assert first["iterations_completed"] == first["iteration_budget"] == 1


def test_native_validator_checks_pair_gathers_and_read_only_calls():
    signature, body = evolution.CLASSIC_CW_PROGRAM.split("\n", 1)
    valid = signature + '\n    """Score candidate pairs."""\n' + body.replace(
        "return ", "savings = ", 1
    ) + "    return np.clip(np.nan_to_num(np.square(savings)), 0, 1e6)\n"
    scorer = evolution.compile_native(valid)
    matrix = np.array([[0, 2, 2], [2, 0, 3], [2, 3, 0]])
    assert scorer(matrix, np.ones(3), 3, np.array([1]), np.array([2])).tolist() == [1]
    with pytest.raises(ValueError, match="unexpected_hook_definition"):
        evolution.compile_native(evolution.CLASSIC_SISR_V2_PROGRAM)
    for expression in ("route_shell_excess", "distance_matrix[:, i_idx]", "np.clip(i_idx, a_min=0, a_max=1)"):
        with pytest.raises(ValueError):
            evolution.compile_native(f"{signature}\n    return {expression}\n")


def test_manifest_and_provider_settings(tmp_path, monkeypatch):
    path = tmp_path / "cvrp_v2_manifest.json"
    assert evolution.main(["write-mux-manifest", "--output", str(path)]) == 0
    panes = json.loads(path.read_text(encoding="utf-8"))["panes"]
    assert len(panes) == 18
    assert {pane["id"] for pane in panes} == {
        f"{method}_s{seed}" for method in evolution.METHODS for seed in evolution.SEEDS
    }
    for pane in panes:
        args = pane["command"]
        assert args[args.index("--request-cap") + 1] == "100"
        assert args[args.index("--eval-workers") + 1] == "4"
        assert args[args.index("--mode") + 1] == "live"
        assert args[args.index("--output-dir") + 1] == str(evolution.DEFAULT_OUTPUT)

    payloads = []

    def post(endpoint, headers, body, deadline):
        assert endpoint == "https://llmapi.paratera.com/v1/chat/completions"
        payloads.append(json.loads(body))
        return 200, json.dumps({"choices": [{"message": {"content": evolution.CLASSIC_CW_PROGRAM}}]})

    monkeypatch.setattr(run_quality_evolution, "http_post_with_deadline", post)
    monkeypatch.setattr(evolution, "load_local_env", lambda: None)
    monkeypatch.setenv("PARATERA_API_KEY", "mock-credential")

    class Dev:
        suite = {"suite_id": evolution.DEV_SUITE, "data_manifest_hash": "test"}

        def solve(self, *args):
            return [(42.0, [[0, 1, 0]])]

    seed = evolution.SEEDS[1]
    result = evolution.run_evolution("native_eoh_cvrp", seed, "live", tmp_path, request_cap=2, evaluator=Dev())
    assert result["dev_iterations"] == 120
    assert [payload["seed"] for payload in payloads] == [seed * 1009 + 1, seed * 1009 + 2]
    for payload in payloads:
        assert payload["model"] == "DeepSeek-V4.1-Flash"
        assert payload["thinking"] == {"type": "disabled"}
        assert payload["temperature"] == 0.7 and payload["max_tokens"] == 3072
