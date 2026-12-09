import json
import sqlite3

import numpy as np
import pytest

from agent_skill_loop.interface_design.obp_v2 import (
    ANYFIT, DEV_SUITE, GUARDED_OPEN_AWARE, NATIVE_RAW, OPEN_AWARE, REGIMES, SELECT_SUITE,
)
from tools import eval_obp_v2, run_obp_quality_evolution, run_obp_v2_evolution as runner


def test_mock_roster_select_and_eval(tmp_path, monkeypatch, capsys):
    original_run = runner.run_obp_v2
    raw_calls = {method: 0 for method in ("native_eoh_obp", "native_reevo_obp")}
    active_method = None
    mock_calls = []
    original_mock = runner._mock_reply

    def mock_reply(space, op):
        mock_calls.append((space, op))
        return original_mock(space, op)

    def checked_run(items, capacity, hook, *, action_space, **options):
        if action_space == NATIVE_RAW:
            assert not options

            def checked_raw(item_raw, rem_raw, cap_raw):
                assert cap_raw == capacity > 1
                assert item_raw in items and isinstance(item_raw, float)
                assert isinstance(rem_raw, np.ndarray) and not rem_raw.flags.writeable
                assert np.all((item_raw <= rem_raw) & (rem_raw <= cap_raw))
                if active_method is not None:
                    raw_calls[active_method] += 1
                return hook(item_raw, rem_raw, cap_raw)

            return original_run(items, capacity, checked_raw, action_space=action_space)
        expected = {"b0": 2, "eps": 0.01} if action_space == GUARDED_OPEN_AWARE else {}
        assert options == expected
        return original_run(items, capacity, hook, action_space=action_space, **options)

    def no_http(*args, **kwargs):
        pytest.fail("mock evolution or racing attempted an HTTP request")

    monkeypatch.setattr(runner, "run_obp_v2", checked_run)
    monkeypatch.setattr(runner, "_mock_reply", mock_reply)
    monkeypatch.setattr(run_obp_quality_evolution, "http_post_with_deadline", no_http)
    dev = runner.ObpV2SuiteEvaluator(DEV_SUITE, workers=2)
    assert len(dev.suite["instances"]) == 32
    assert {case["obp_regime"] for case in dev.suite["instances"]} == set(REGIMES)
    seed = runner.SEEDS[0]
    reports = {}
    for method, config in runner.METHODS.items():
        active_method = method
        start = len(mock_calls)
        # Two stagnant 15-call windows still fit if the first window improves.
        cap = 46 if method == "ours_v2_math_obp_af" else 4
        report = runner.run_obp_v2_evolution(method, seed, "mock", tmp_path,
                                              request_cap=cap, evaluator=dev)
        reports[method] = report
        assert report["status"] == "complete" and report["dev_suite"] == DEV_SUITE
        assert report["live_api_calls"] == 0
        assert report["api_calls_used"] == len(mock_calls) - start == cap
        assert len(report["incumbent"]["dev_bins_vector"]) == 32
        assert [event["provider_seed"] for event in report["events"]] == [
            seed * 1009 + slot for slot in range(1, cap + 1)
        ]
        assert all(("theorem_feedback" in event) == config.feedback for event in report["events"])
        if method == "ours_v2_math_obp_af":
            assert any(event["operator"] == "directed_restart" for event in report["events"])
        elif not config.restart:
            assert not report["windows"]
        cell = tmp_path / "mock" / f"{method}_s{seed}"
        assert json.loads((cell / "evolution.json").read_text())["api_calls_used"] == cap
        assert (cell / "requests.sqlite3").read_bytes().startswith(b"SQLite format 3")
    assert all(raw_calls.values())
    assert [event["operator"] for event in reports["native_reevo_obp"]["events"]] == [
        "reflect_short", "crossover", "reflect_long", "mutation",
    ]

    active_method = None
    before = len(mock_calls)
    race = runner.race_obp_v2_action_spaces(dev)
    assert len(mock_calls) == before
    assert race["api_calls"] == 0 and race["suite"] == DEV_SUITE
    assert set(race["scorecard"]) == {ANYFIT, OPEN_AWARE, GUARDED_OPEN_AWARE}
    assert all(row["api_calls"] == 0 and len(row["bins_by_stream"]) == 32
               for row in race["scorecard"].values())
    assert reports[runner.RACING_METHOD]["racing"] == race
    assert reports[runner.RACING_METHOD]["action_space"] == race["selected_action_space"]

    assert runner.main(["select", "--output-dir", str(tmp_path), "--eval-workers", "2"]) == 0
    selection = json.loads((tmp_path / "selection.json").read_text())
    assert selection["suite"] == SELECT_SUITE and len(selection["cells"]) == len(reports)
    exported = set()
    for suffix, space in (("native_raw", NATIVE_RAW), ("anyfit", ANYFIT), ("open_aware", OPEN_AWARE),
                          ("guarded_open_aware", GUARDED_OPEN_AWARE)):
        path = tmp_path / f"solvers_{suffix}.json"
        solvers = eval_obp_v2.load_solvers(path)
        assert solvers and all(solver.action_space == space for solver in solvers)
        names = {solver.name for solver in solvers}
        exported.update(names)
        assert eval_obp_v2.main(["--suite", SELECT_SUITE, "--solvers-json", str(path), "--json"]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["suite"] == SELECT_SUITE
        assert names <= {row["solver"] for row in result["summary"] if row["n_instances"] == 32}
    assert exported == set(selection["cells"])


def test_live_request_contract_and_manifest(tmp_path, monkeypatch):
    seed = runner.SEEDS[0]
    model_payloads = []

    def fake_http(endpoint, headers, body, timeout):
        assert endpoint == "https://llmapi.paratera.com/v1/chat/completions"
        assert headers["Authorization"] == "Bearer fake-key"
        payload = json.loads(body)
        model_payloads.append(payload)
        prompt = payload["messages"][0]["content"]
        assert runner.NATIVE_HEADER in prompt and runner.V2_HEADER not in prompt
        assert "Theorem" not in prompt and "shadow" not in prompt
        assert "positional arguments only, no if/for" in prompt and "always use np.exp" in prompt
        program = runner.NATIVE_HEADER + '\n    """Raw rule."""\n    return -rem_raw\n'
        return 200, json.dumps({"choices": [{"message": {"content": program}}]})

    monkeypatch.setenv("PARATERA_API_KEY", "fake-key")
    monkeypatch.setattr(runner, "load_local_env", lambda: None)
    monkeypatch.setattr(run_obp_quality_evolution, "http_post_with_deadline", fake_http)
    report = runner.run_obp_v2_evolution("native_eoh_obp", seed, "live", tmp_path,
                                          request_cap=2, eval_workers=1)
    assert report["live_api_calls"] == 2
    assert all(event["status"] == "duplicate" for event in report["events"])
    assert [payload["seed"] for payload in model_payloads] == [seed * 1009 + 1, seed * 1009 + 2]
    for payload in model_payloads:
        assert payload["model"] == "DeepSeek-V4.1-Flash"
        assert payload["thinking"] == {"type": "disabled"}
        assert payload["temperature"] == 0.7 and payload["max_tokens"] == 3072
    ledger = tmp_path / "live" / f"native_eoh_obp_s{seed}" / "requests.sqlite3"
    with sqlite3.connect(ledger) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)

    output = tmp_path / "obp_v2_manifest.json"
    assert runner.main(["write-mux-manifest", "--output", str(output), "--output-dir", str(tmp_path)]) == 0
    panes = json.loads(output.read_text())["panes"]
    assert len(panes) == 21
    assert {pane["id"] for pane in panes} == {
        f"{method}_s{run_seed}" for method in runner.METHODS for run_seed in (20261124, 20261125, 20261126)
    }
    assert all(pane["command"][2:4] == ["--mode", "live"] and
               pane["command"][-6:-2] == ["--request-cap", "60", "--eval-workers", "4"] for pane in panes)


@pytest.mark.parametrize("body", [
    "return math.exp(rem_raw)",
    "return np.exp(rem_raw, out=rem_raw)",
    "return np.exp(rem_raw, rem_raw)",
    "return rem_raw if item_raw < cap_raw else -rem_raw",
    "rem_raw[0] = 0\n    return rem_raw",
])
def test_rejects_calls_and_statements_outside_prompt_contract(body):
    with pytest.raises(ValueError):
        runner._normalize_program(f"{runner.NATIVE_HEADER}\n    {body}\n", NATIVE_RAW)
