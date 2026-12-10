"""Frozen default-off parity and opt-in OBP deduplication contracts."""
from __future__ import annotations

import ast
import hashlib
import itertools
import json
import os
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from agent_skill_loop.bilevel_v3 import budget_ledger, kb_adapter, outer_orchestrator as outer
from agent_skill_loop.bilevel_v3 import obp_dedup
from research_agent.tools import kb_tools
from tools import run_bilevel_v3 as runner, run_quality_evolution as provider


ROOT = Path(__file__).resolve().parents[1]
FLAGS = ("obp_skeleton_prompt", "obp_diversity_parents", "obp_adaptive_temperature", "obp_dedup_all")
VERSIONS = ("skeleton_spec_version", "temperature_schedule_version", "parent_selection_version")
STAMP = "2026-12-10T00:00:00+00:00"
CASES = {
    "cvrp": {"depot": [0, 0], "customer_coordinates": [[1, 0], [0, 1]],
             "demands": [1, 1], "capacity": 10, "k_vehicles": 1},
    "tsp": {"coordinates": [[0, 0], [1, 0], [0, 2]]},
    "obp": {"items": [3, 5, 2], "capacity": 10},
}
VERIFY_RELEASE = lru_cache(maxsize=1)(kb_tools.verify_pinned_release)
READ_ENTRY = lru_cache(maxsize=64)(kb_tools.read_entry)


def _baseline(module, blob):
    # Pin the pre-Wave 2B Git blobs so the reference cannot follow the implementation.
    source = subprocess.check_output(["git", "cat-file", "blob", blob], cwd=ROOT)
    frozen = ModuleType(f"{module.__name__}_wave2b_reference")
    frozen.__file__, frozen.__package__ = module.__file__, module.__package__
    exec(compile(source, frozen.__file__, "exec"), frozen.__dict__)
    return frozen


@pytest.fixture(scope="module")
def pre_edit():
    return (
        _baseline(outer, "5eebcc4c94e01b09e67926cc7b8985e0575a930d"),
        _baseline(runner, "781fddbd6e7cae3991b4d78cb0a5cfcf6367db76"),
    )


def _source(task, config, coefficient, operator=ast.Add):
    tree = ast.parse(outer.neutral_probe_program(task, config))
    fn = tree.body[0]
    ret = fn.body[-1]
    ret.value = ast.BinOp(ret.value, operator(), ast.BinOp(
        ast.Constant(coefficient), ast.Mult(), ast.Name(id=fn.args.args[0].arg, ctx=ast.Load()),
    ))
    return ast.unparse(tree) + "\n"


def _run(engine, task, path, monkeypatch, *, crash=False, crash_before_reserve=False,
         crash_after_reserve=False, formal=False, exercise_fixed=False, **switches):
    dedup_enabled = any(switches.values())
    with monkeypatch.context() as patch:
        request_ids = itertools.count(1)
        ticks = itertools.count(0, 0.25)
        patch.setattr(budget_ledger, "uuid", SimpleNamespace(
            uuid4=lambda: SimpleNamespace(hex=f"{next(request_ids):032x}"),
        ))
        patch.setattr(budget_ledger, "_utc_now", lambda: STAMP)
        patch.setattr(kb_adapter, "utc_now", lambda: STAMP)
        patch.setattr(kb_tools, "utc_now", lambda: STAMP)
        patch.setattr(kb_tools, "verify_pinned_release", VERIFY_RELEASE)
        patch.setattr(kb_tools, "read_entry", READ_ENTRY)
        patch.setattr(engine, "time", SimpleNamespace(perf_counter=lambda: next(ticks)))
        patch.setattr(engine, "load_dev_suite", lambda _: {
            "split": "dev", "instances": [{"instance_id": "synthetic", **CASES[task]}],
        })
        if exercise_fixed:
            patch.setitem(engine._WINDOWS, "online_bin_packing", 3)

        evaluations, payloads, prompts, commits = [], [], [], []

        def evaluate(config, program, **options):
            evaluations.append((config.config_id, program, options))
            ret = ast.parse(program).body[0].body[-1].value
            # Scripted candidates rank ahead of neutral probes, with three numeric
            # variants of the same structure ahead of the first different structure.
            coefficient = getattr(getattr(getattr(ret, "right", None), "left", None), "value", None)
            return {"score": float(coefficient if type(coefficient) is int else 100)}

        @contextmanager
        def worker(*_args):
            yield SimpleNamespace(evaluate=evaluate)

        patch.setattr(engine, "DevEvaluationWorker", worker)

        inner_index = itertools.count(1)

        def fake_http(_endpoint, _headers, payload, _deadline):
            payloads.append(payload)
            request = json.loads(payload)
            prompt = request["messages"][0]["content"]
            prompts.append(prompt.encode("utf-8"))
            spec = json.loads(prompt[prompt.index("{"):])
            if len(payloads) == 1:
                proposals = [config.to_dict() for config in outer.enumerate_legal_configs(task)[:6]]
                content = json.dumps({"solver_configs": proposals, "rationale": "synthetic"})
            elif prompt.startswith("Return JSON with add_card_ids"):
                content = '{"add_card_ids": []}'
            else:
                inner = next(inner_index)
                if inner == 3:
                    return 503, b"{}"
                if inner == 4 or (exercise_fixed and inner == 10):
                    content = "invalid source !"
                else:
                    config = outer.SolverConfig.from_dict(spec["active_config"])
                    operator = {7: ast.Sub, 8: ast.Mult, 9: ast.Add}.get(inner, ast.Add)
                    content = _source(task, config, 1 if inner == 2 else inner, operator)
            message = {"choices": [{"message": {"content": content}}],
                       "usage": {"prompt_tokens": 13, "completion_tokens": 21}}
            return 200, json.dumps(message).encode("utf-8")

        patch.setattr(provider, "http_post_with_deadline", fake_http)
        if dedup_enabled and not formal:
            init = engine._Search.__init__

            def scripted_mock(search, *args, **kwargs):
                init(search, *args, **kwargs)
                search.reply = lambda prompt, seed, usage, **options: engine._live_reply(
                    prompt, seed, "test-key", usage, **options,
                )

            patch.setattr(engine._Search, "__init__", scripted_mock)
        write = engine._atomic_json

        def capture_write(destination, value):
            write(destination, value)
            if destination == path / "checkpoint_state.json":
                commits.append(destination.read_bytes())

        patch.setattr(engine, "_atomic_json", capture_write)
        finish = budget_ledger.BilevelBudgetLedger.finish

        def crash_after_commit(ledger, slot, *args, **kwargs):
            finish(ledger, slot, *args, **kwargs)
            if slot.index == 10:
                raise RuntimeError("synthetic crash after durable reply")

        reserve = budget_ledger.BilevelBudgetLedger.reserve
        mark_sent = budget_ledger.BilevelBudgetLedger.mark_sent

        def crash_at_reservation(ledger, **kwargs):
            if kwargs["attempt"] == 10:
                raise RuntimeError("synthetic crash before reservation")
            return reserve(ledger, **kwargs)

        def strand_reservation(ledger, slot):
            if slot.index == 10:
                raise RuntimeError("synthetic crash after reservation")
            return mark_sent(ledger, slot)

        kwargs = dict(run_id="scripted-search", seed=82, outer_cap=2 if exercise_fixed else 1,
                      inner_cap=12 if exercise_fixed else 10,
                      api_key="test-key", release_dir=ROOT / kb_adapter.DEFAULT_KB_RELEASE_DIR, **switches)
        if formal:
            kwargs.update(stage=budget_ledger.STAGE2, outer_cap=3, inner_cap=None, total_cap=60)
        elif dedup_enabled:
            kwargs.update(mock=True, allow_nonstandard_budget=True)
        pending = None
        if crash:
            patch.setattr(budget_ledger.BilevelBudgetLedger, "finish", crash_after_commit)
            with pytest.raises(RuntimeError, match="synthetic crash after durable reply"):
                engine.run_bilevel_v3(task, path, **kwargs)
            assert len(payloads) == 10
        if crash_before_reserve:
            patch.setattr(budget_ledger.BilevelBudgetLedger, "reserve", crash_at_reservation)
            with pytest.raises(RuntimeError, match="synthetic crash before reservation"):
                engine.run_bilevel_v3(task, path, **kwargs)
            assert len(payloads) == 9
            patch.setattr(budget_ledger.BilevelBudgetLedger, "reserve", reserve)
            checkpoint = path / "checkpoint_state.json"
            original = checkpoint.read_bytes()
            tampered = json.loads(original)
            tampered["pending_call"]["temperature"] = 0.90
            checkpoint.write_text(json.dumps(tampered), encoding="utf-8")
            before = checkpoint.read_bytes()
            with pytest.raises(ValueError, match="bilevel_pending_temperature_mismatch"):
                engine.run_bilevel_v3(task, path, resume=True, **kwargs)
            assert checkpoint.read_bytes() == before and len(payloads) == 9
            checkpoint.write_bytes(original)
        if crash_after_reserve:
            patch.setattr(budget_ledger.BilevelBudgetLedger, "mark_sent", strand_reservation)
            with pytest.raises(RuntimeError, match="synthetic crash after reservation"):
                engine.run_bilevel_v3(task, path, **kwargs)
            assert len(payloads) == 9
            with closing(sqlite3.connect(path / "budget.sqlite3")) as connection:
                assert connection.execute(
                    "SELECT state FROM attempts WHERE slot_index = 10"
                ).fetchone() == ("reserved",)
            patch.setattr(budget_ledger.BilevelBudgetLedger, "mark_sent", mark_sent)
        interrupted = crash or crash_before_reserve or crash_after_reserve
        if interrupted:
            pending = json.loads((path / "checkpoint_state.json").read_bytes())["pending_call"]
            assert pending["status"] == "inflight"
            assert (path / "budget.sqlite3").is_file()
        state = engine.run_bilevel_v3(task, path, resume=interrupted, **kwargs)
        with closing(sqlite3.connect(path / "budget.sqlite3")) as connection:
            ledger_rows = connection.execute("SELECT * FROM attempts ORDER BY slot_index").fetchall()
            ledger_metadata = connection.execute("SELECT * FROM metadata").fetchall()
            schema = connection.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()

    assert state["search_complete"]
    if formal:
        assert len(ledger_rows) == 60 and len(payloads) == 60 - int(crash_after_reserve)
    else:
        assert len(payloads) == len(ledger_rows) == (14 if exercise_fixed else 11)
        statuses = ["ok", "duplicate_source", "provider_error", "compile_error", *["ok"] * 5]
        assert [row["status"] for row in state["history"]] == statuses + (
            ["compile_error", "ok", "ok"] if exercise_fixed else ["ok"]
        )
    files = {
        name: (path / name).read_bytes() for name in (
            "archive.json", "checkpoint_state.json", "snapshots.json", "agent_artifacts/kb_events.jsonl",
        )
    }
    transcript = (prompts, payloads, ledger_rows, ledger_metadata, schema, evaluations, commits, files)
    return SimpleNamespace(state=state, transcript=transcript, payloads=payloads, pending=pending)


@pytest.mark.parametrize("task", CASES)
def test_default_off_matches_pre_edit_bytes(tmp_path, monkeypatch, pre_edit, task):
    reference, old_cli = pre_edit
    old = _run(reference, task, tmp_path / "reference", monkeypatch, crash=True)
    new = _run(outer, task, tmp_path / "explicit-off", monkeypatch, crash=True,
               **dict.fromkeys(FLAGS, False))
    assert new.transcript == old.transcript
    assert not (tmp_path / "explicit-off" / "run_manifest.json").exists()
    assert (tmp_path / "explicit-off" / "budget.sqlite3").read_bytes() == (
        tmp_path / "reference" / "budget.sqlite3"
    ).read_bytes()

    paths = [tmp_path / "pre-edit-manifest.json", tmp_path / "default-manifest.json"]
    for options in ([], ["--output-dir", str(tmp_path / "same-mux-root")]):
        for cli, output in zip((old_cli, runner), paths):
            assert cli.main(["--task", task, "--write-manifest", str(output),
                             "--seed", "82", "--mock", *options]) == 0
        assert paths[0].read_bytes() == paths[1].read_bytes()


@pytest.mark.parametrize("task", ("cvrp", "tsp"))
@pytest.mark.parametrize("flag", FLAGS)
def test_non_obp_switch_fails_before_loading_suite(task, flag, tmp_path, monkeypatch):
    def unexpected_suite(_task):
        pytest.fail("loaded a suite before validating the OBP-only flags")

    monkeypatch.setattr(outer, "load_dev_suite", unexpected_suite)
    with pytest.raises(ValueError):
        outer.run_bilevel_v3(task, tmp_path / "run", **{flag: True})
    with pytest.raises(ValueError):
        runner.main(["--task", task, "--" + flag.replace("_", "-"),
                     "--write-manifest", str(tmp_path / "mux.json")])


def _inner_requests(result):
    payloads = [json.loads(data) for data in result.payloads]
    payloads = [payload for payload in payloads if payload["messages"][0]["content"].startswith("Return Python")]
    prompts = [payload["messages"][0]["content"] for payload in payloads]
    return [json.loads(prompt[prompt.index("{"):]) for prompt in prompts], [
        payload["temperature"] for payload in payloads
    ]


def test_switches_are_independent_and_preset_is_compositional(tmp_path, monkeypatch):
    runs = {
        mode: _run(outer, "obp", tmp_path / mode, monkeypatch, **({mode: True} if mode != "off" else {}))
        for mode in ("off", *FLAGS)
    }
    responses = {mode: _inner_requests(run) for mode, run in runs.items()}
    default_prompts, default_temperature = responses["off"]
    default_parents = [item["elite_parents"] for item in default_prompts]
    prompt_only, prompt_temperature = responses[FLAGS[0]]
    diversity_only, diversity_temperature = responses[FLAGS[1]]
    temperature_only, adaptive = responses[FLAGS[2]]
    preset, preset_temperature = responses[FLAGS[3]]
    assert prompt_temperature == diversity_temperature == default_temperature == [0.7] * 10
    assert adaptive == preset_temperature == [0.7] * 8 + [0.55] * 2
    assert [item["elite_parents"] for item in prompt_only] == default_parents
    assert [item["elite_parents"] for item in temperature_only] == default_parents
    diversity_parents = [item["elite_parents"] for item in diversity_only]
    assert diversity_parents != default_parents
    assert [item["elite_parents"] for item in preset] == diversity_parents
    summary = "obp_skeleton_summary"
    assert all(summary not in item for stream in (default_prompts, diversity_only, temperature_only) for item in stream)
    assert [item[summary] for item in preset] == [item[summary] for item in prompt_only]
    [stats] = runs[FLAGS[0]].state["obp_skeletons"].values()
    assert stats["duplicate_count"] == 4
    assert sorted(entry["count"] for entry in stats["distinct"].values()) == [1, 1, 5]
    final_summary = prompt_only[-1][summary]["recent"]
    assert [entry["count"] for entry in final_summary] == [1, 1, 4]
    history = runs[FLAGS[0]].state["history"]
    assert [entry["skeleton_sha256"] for entry in final_summary] == [
        history[index]["skeleton_sha256"] for index in (7, 6, 0)
    ]
    assert all(entry["example"] for entry in final_summary)
    for mode in FLAGS:
        identity = runs[mode].state["identity"]
        assert [identity[flag] for flag in FLAGS] == [mode in (flag, FLAGS[3]) for flag in FLAGS]
        assert all(identity[key] for key in VERSIONS)
        manifest = json.loads((tmp_path / mode / "run_manifest.json").read_bytes())
        assert all(manifest[key] == identity[key] for key in (*FLAGS, *VERSIONS))
        with closing(sqlite3.connect(tmp_path / mode / "budget.sqlite3")) as connection:
            binding = json.loads(connection.execute("SELECT binding FROM obp_dedup_metadata").fetchone()[0])
        assert binding["identity_sha256"] == outer.archive_sha256(identity)
        assert all(binding[key] == identity[key] for key in (*FLAGS, *VERSIONS))

    mux_path = tmp_path / "preset-mux.json"
    assert runner.main([
        "--task", "obp", "--obp-dedup-all", "--budget-mode", "stage2_equal_total",
        "--total-budget", "60", "--outer-budget-cap", "3", "--write-manifest", str(mux_path),
    ]) == 0
    mux = json.loads(mux_path.read_bytes())
    assert all(mux[flag] for flag in FLAGS)
    assert "--obp-dedup-all" in mux["panes"][0]["command"]


@pytest.mark.parametrize("budget", [
    ["--total-budget", "60", "--outer-budget-cap", "3"],
    ["--stage", "stage2", "--total-cap", "59", "--outer-cap", "3"],
    ["--stage", "stage2", "--total-cap", "60", "--outer-cap", "2"],
    ["--stage", "stage2"],
    ["--stage", "stage2", "--total-cap", "60", "--outer-cap", "3", "--inner-cap", "0"],
    ["--stage", "stage2", "--total-cap", "60", "--outer-cap", "3", "--inner-cap", "57"],
])
def test_dedup_budget_rejected_before_launch_or_manifest(tmp_path, monkeypatch, budget):
    def unexpected_launch(*args, **kwargs):
        pytest.fail("launch started before checking the preregistered budget")

    monkeypatch.setattr(runner, "run_bilevel_v3", unexpected_launch)
    manifest = tmp_path / "mux.json"
    argv = ["--task", "obp", "--obp-adaptive-temperature", *budget]
    for extra in ([], ["--write-manifest", str(manifest)]):
        with pytest.raises(ValueError, match="OBP dedup requires"):
            runner.main([*argv, *extra])
    assert not manifest.exists()


def test_nonstandard_dedup_budget_requires_explicit_override(tmp_path, monkeypatch):
    monkeypatch.setattr(outer, "load_dev_suite", lambda _: pytest.fail("suite loaded before budget validation"))
    with pytest.raises(ValueError, match="OBP dedup requires"):
        outer.run_bilevel_v3("obp", tmp_path / "run", obp_skeleton_prompt=True, inner_cap=10, outer_cap=1)

    manifest = tmp_path / "synthetic.json"
    override = "--allow-nonstandard-dedup-budget"
    assert runner.main([
        "--task", "obp", "--obp-skeleton-prompt", "--mock", "--inner-cap", "10", "--outer-cap", "1",
        override, "--write-manifest", str(manifest),
    ]) == 0
    [pane] = json.loads(manifest.read_bytes())["panes"]
    assert override in pane["command"]


@pytest.mark.parametrize("extra", [{"inner_cap": 0}, {"inner_cap": 57}, {"allow_nonstandard_budget": True}])
def test_paid_budget_rejected_before_suite_or_write(tmp_path, monkeypatch, extra):
    monkeypatch.setattr(outer, "load_dev_suite", lambda _: pytest.fail("loaded suite before budget validation"))
    run_dir = tmp_path / "run"
    expected = "requires --mock" if "allow_nonstandard_budget" in extra else "OBP dedup requires"
    with pytest.raises(ValueError, match=expected):
        outer.run_bilevel_v3("obp", run_dir, stage=budget_ledger.STAGE2, total_cap=60,
                             outer_cap=3, obp_dedup_all=True, **extra)
    assert not run_dir.exists()
    if "allow_nonstandard_budget" in extra:
        argv = ["--task", "obp", "--obp-dedup-all", "--allow-nonstandard-dedup-budget"]
        manifest = tmp_path / "mux.json"
        for options in ([], ["--write-manifest", str(manifest)]):
            with pytest.raises(ValueError, match=expected):
                runner.main([*argv, *options])
        assert not manifest.exists()


def test_default_obp_paths_and_mux_panes_are_isolated(tmp_path, monkeypatch, pre_edit):
    _, old_cli = pre_edit
    launched = []

    def record_launch(task, run_dir, **options):
        launched.append(run_dir)
        return {"budget": {}, "active_config": {"config_id": "fixture"}}

    monkeypatch.setattr(runner, "run_bilevel_v3", record_launch)
    monkeypatch.setattr(old_cli, "run_bilevel_v3", record_launch)
    common = ["--task", "obp", "--stage", "stage2", "--total-cap", "60", "--outer-cap", "3", "--seed", "82"]
    old_cli.main(common)
    for flags, pane_id in (
        ([], "obp_s82"), (["--obp-dedup-all"], "obp_dedup_all_s82"),
        (["--obp-skeleton-prompt"], "obp_dedup_skeleton_s82"),
        (["--obp-diversity-parents"], "obp_dedup_diversity_s82"),
        (["--obp-adaptive-temperature"], "obp_dedup_temperature_s82"),
        (["--obp-skeleton-prompt", "--obp-diversity-parents"], "obp_dedup_skeleton_diversity_s82"),
    ):
        runner.main([*common, *flags])
        manifest = tmp_path / f"{pane_id}.json"
        runner.main([*common, *flags, "--write-manifest", str(manifest)])
        [pane] = json.loads(manifest.read_bytes())["panes"]
        assert pane["id"] == pane_id == launched[-1].name
        assert Path(pane["command"][pane["command"].index("--output-dir") + 1]) == launched[-1]
    assert launched[0] == launched[1] and len(set(launched)) == len(launched) - 1


def test_cross_arm_resume_rejected_before_writable_ledger(tmp_path, monkeypatch):
    path = tmp_path / "run"
    run = _run(outer, "obp", path, monkeypatch, obp_skeleton_prompt=True)
    ledger = path / "budget.sqlite3"
    checkpoint = path / "checkpoint_state.json"
    original = ledger.read_bytes()
    monkeypatch.setattr(outer, "load_dev_suite", lambda _: {
        "split": "dev", "instances": [{"instance_id": "synthetic", **CASES["obp"]}],
    })
    monkeypatch.setattr(budget_ledger.BilevelBudgetLedger, "_connect",
                        lambda self: pytest.fail("opened ledger for writes before resume checks"))
    kwargs = dict(resume=True, run_id="scripted-search", seed=82, outer_cap=1, inner_cap=10, mock=True,
                  allow_nonstandard_budget=True, release_dir=ROOT / kb_adapter.DEFAULT_KB_RELEASE_DIR,
                  obp_diversity_parents=True)
    with pytest.raises(ValueError, match="checkpoint_identity_mismatch"):
        outer.run_bilevel_v3("obp", path, **kwargs)
    assert ledger.read_bytes() == original

    # A checkpoint from the requested arm still cannot authorize another arm's ledger.
    other_arm = obp_dedup.ObpDedupSwitches.for_task("obp", diversity_parents=True)
    run.state["identity"].update(other_arm.metadata())
    checkpoint.write_text(json.dumps(run.state), encoding="utf-8")
    before = checkpoint.read_bytes()
    with pytest.raises(ValueError, match="budget arm or run identity metadata mismatch"):
        outer.run_bilevel_v3("obp", path, **kwargs)
    assert ledger.read_bytes() == original and checkpoint.read_bytes() == before

    with closing(sqlite3.connect(ledger)) as connection:
        [old_binding] = connection.execute("SELECT binding FROM obp_dedup_metadata").fetchone()
        expected_binding = json.dumps({
            "arm": other_arm.arm_tag, "identity_sha256": outer.archive_sha256(run.state["identity"]),
            **other_arm.metadata(),
        }, sort_keys=True)
        connection.execute("UPDATE obp_dedup_metadata SET binding = ?", (expected_binding,))
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        connection.execute("UPDATE obp_dedup_metadata SET binding = ?", (old_binding,))
        connection.commit()
        # Only the WAL contains the mismatch. Reject it without checkpointing or rewriting it.
        wal = ledger.with_name(ledger.name + "-wal")
        original_with_wal = ledger.read_bytes(), wal.read_bytes()
        with pytest.raises(ValueError, match="budget arm or run identity metadata mismatch"):
            outer.run_bilevel_v3("obp", path, **kwargs)
        assert (ledger.read_bytes(), wal.read_bytes()) == original_with_wal


def test_formal_budget_requires_checkpoint_evidence_after_reservation_recovery(tmp_path, monkeypatch):
    path = tmp_path / "formal"
    run = _run(outer, "obp", path, monkeypatch, formal=True, crash_after_reserve=True,
               obp_adaptive_temperature=True)
    assert run.pending["purpose"] == "inner_evolve" and run.pending["temperature"] == 0.55
    assert run.pending["attempt"] is None
    applied = [event for event in run.state["events"]
               if event["event"] == "request_applied" and event["attempt"] == 10]
    assert len(applied) == 1 and applied[0]["transport_status"] == "unknown"
    assert applied[0]["temperature"] == run.state["history"][8]["temperature"] == 0.55
    assert run.state["budget"]["total_used"] == 60 and run.state["formal_budget_reconciled"] is True
    assert json.loads((path / "checkpoint_state.json").read_bytes())["formal_budget_reconciled"] is True
    with closing(sqlite3.connect(path / "budget.sqlite3")) as connection:
        assert connection.execute("SELECT state, sent_at FROM attempts WHERE slot_index = 10").fetchone() == (
            "unknown", None,
        )
        assert connection.execute("SELECT COUNT(*) FROM attempts WHERE state IN ('reserved', 'sent')").fetchone() == (0,)
        assert connection.execute("SELECT COUNT(*) FROM attempts WHERE state != 'cancelled'").fetchone() == (60,)
        charged = connection.execute("SELECT slot_index, kind, purpose, state FROM attempts").fetchall()

    assert outer._Search._formal_artifacts_match(SimpleNamespace(state=run.state), charged)
    for field, invalid in (("score", None), ("score", True), ("score", float("inf")),
                           ("eval_step", 0), ("eval_step", True), ("eval_step", 1.0)):
        state = deepcopy(run.state)
        row = next(row for row in state["history"] if row["status"] == "ok")
        entry = next(entry for entry in state["archive"] if entry["generation_meta"].get("attempt") == row["attempt"])
        target = entry["dev_metrics"] if field == "score" else entry
        if invalid is None:
            row.pop(field)
        else:
            row[field] = invalid
        target[field] = invalid
        assert not outer._Search._formal_artifacts_match(SimpleNamespace(state=state), charged)

    for invalid in ("incomplete", "unknown_config", "missing_score", "zero_step"):
        state = deepcopy(run.state)
        probe = next(entry for entry in state["archive"] if entry["generation_meta"]["source"] == "successive_halving")
        if invalid == "incomplete":
            state.pop("halving_complete")
        elif invalid == "unknown_config":
            probe["solver_config"]["config_id"] = "unproposed"
        elif invalid == "missing_score":
            probe["dev_metrics"].pop("score")
        else:
            probe["eval_step"] = 0
        assert not outer._Search._formal_artifacts_match(SimpleNamespace(state=state), charged)

    checkpoint = path / "checkpoint_state.json"
    monkeypatch.setattr(outer, "load_dev_suite", lambda _: {
        "split": "dev", "instances": [{"instance_id": "synthetic", **CASES["obp"]}],
    })
    monkeypatch.setattr(provider, "http_post_with_deadline", lambda *_: pytest.fail("unexpected API request"))
    def resume():
        return outer.run_bilevel_v3(
            "obp", path, run_id="scripted-search", seed=82, stage=budget_ledger.STAGE2,
            total_cap=60, outer_cap=3, resume=True, api_key="test-key",
            release_dir=ROOT / kb_adapter.DEFAULT_KB_RELEASE_DIR, obp_adaptive_temperature=True,
        )

    assert resume()["formal_budget_reconciled"] is True
    before = checkpoint.read_bytes()
    archive = path / "archive.json"
    original = archive.read_bytes()
    tampered = json.loads(original)
    tampered["entries"].pop()
    archive.write_text(json.dumps(tampered), encoding="utf-8")
    archive_before = archive.read_bytes()
    with pytest.raises(ValueError, match="archive_sha256_mismatch"):
        resume()
    assert checkpoint.read_bytes() == before and archive.read_bytes() == archive_before
    archive.write_bytes(original)

    recorded = json.loads(before)
    recorded.update(events=[], history=[])
    checkpoint.write_text(json.dumps(recorded), encoding="utf-8")
    with pytest.raises(ValueError, match=r"formal_budget_reconciliation_failed: total_used=60, unsettled=0"):
        resume()
    failed = json.loads(checkpoint.read_bytes())
    assert failed["formal_budget_reconciled"] is False and failed["search_complete"] is False


def test_bilevel_rejects_protected_child_before_lock_or_manifest(tmp_path, monkeypatch, capsys):
    from agent_skill_loop import path_guards
    from tools import verify_separability_theory as cli_guard

    repo = tmp_path / "repo"
    protected = repo / "experiments/bilevel_v3/stage2"
    protected.mkdir(parents=True)
    outputs = tmp_path / "output"
    run = outputs / "obp_s82"
    run.mkdir(parents=True)
    (protected / "kb_events.jsonl").write_bytes(b"frozen")
    alias = run / "agent_artifacts"
    if os.name == "nt":
        from _winapi import CreateJunction
        CreateJunction(str(protected), str(alias))
    else:
        alias.symlink_to(protected, target_is_directory=True)
    monkeypatch.setattr(path_guards, "REPO", repo)
    monkeypatch.setattr(cli_guard, "REPO", repo)

    with pytest.raises(ValueError, match="Output cannot be written"):
        outer.run_bilevel_v3("obp", run, mock=True)
    manifest = tmp_path / "mux.json"
    for args in (["--output-dir", str(run)],
                 ["--output-dir", str(outputs), "--write-manifest", str(manifest)]):
        with pytest.raises(SystemExit) as error:
            runner.main(["--task", "obp", "--seed", "82", "--mock", *args])
        assert error.value.code == 2 and "Output cannot be written" in capsys.readouterr().err
    assert not manifest.exists() and not (run / "bilevel.lock").exists()
    assert (protected / "kb_events.jsonl").read_bytes() == b"frozen"


def test_adaptive_temperature_is_persisted_with_the_request(tmp_path, monkeypatch):
    run = _run(outer, "obp", tmp_path / "adaptive", monkeypatch, crash=True, exercise_fixed=True,
               obp_adaptive_temperature=True)
    _, temperatures = _inner_requests(run)
    assert run.pending["purpose"] == "inner_evolve" and run.pending["temperature"] == temperatures[8] == 0.55
    assert [item["temperature"] for item in run.state["history"]] == temperatures
    events = [event for event in run.state["events"] if event["event"] == "request_applied"]
    actual = [json.loads(payload)["temperature"] for payload in run.payloads]
    assert [event["temperature"] for event in events] == actual
    assert events[0]["purpose"] == "outer_cold_start"
    assert events[5]["purpose"] == "inner_repair" and events[5]["temperature"] == 0.7
    assert [event["purpose"] for event in events[10:]] == [
        "inner_evolve", "outer_stagnation_intervention", "inner_repair", "inner_evolve",
    ]
    assert actual[10:] == [0.55, 0.7, 0.7, 0.55]


def test_adaptive_temperature_is_reused_after_unreserved_crash(tmp_path, monkeypatch):
    run = _run(outer, "obp", tmp_path / "adaptive", monkeypatch, crash_before_reserve=True,
               obp_adaptive_temperature=True)
    _, temperatures = _inner_requests(run)
    assert run.pending["attempt"] is None
    assert run.pending["temperature"] == temperatures[8] == run.state["history"][8]["temperature"] == 0.55
    event = next(row for row in run.state["events"] if row["event"] == "request_applied" and row["attempt"] == 10)
    assert event["temperature"] == temperatures[8]


@pytest.mark.parametrize("purpose", ("inner_repair", "outer_cold_start_retry"))
def test_dispatch_rejects_tampered_fixed_temperature(purpose):
    search = outer._Search.__new__(outer._Search)
    search.obp_dedup = obp_dedup.ObpDedupSwitches(adaptive_temperature=True)
    search.state = {"pending_call": {"purpose": purpose, "before": 5, "temperature": 0.90}}
    search.ledger = SimpleNamespace(snapshot=lambda: {"total_used": 5})
    search._save = lambda: pytest.fail("wrote before verifying temperature")
    with pytest.raises(ValueError, match="bilevel_pending_temperature_mismatch"):
        search._request(purpose, "fixture prompt")


def test_kb_release_guard_and_paid_pin(tmp_path, monkeypatch):
    from agent_skill_loop import path_guards

    repo = tmp_path / "Projects" / "repo"
    monkeypatch.setattr(path_guards, "REPO", repo)
    monkeypatch.setattr(outer, "load_dev_suite", lambda _: pytest.fail("loaded suite before release validation"))
    output = tmp_path / "run"
    for path in (repo / ".secrets", tmp_path / ".agent_skill_custody"):
        with pytest.raises(ValueError, match="exported to a public path"):
            outer.run_bilevel_v3("obp", output, mock=True, release_dir=path)
    for override in ({"release_id": "other"}, {"manifest_sha256": "0" * 64}):
        with pytest.raises(ValueError, match="paid_obp_dedup_requires_pinned_kb_release"):
            outer.run_bilevel_v3("obp", output, obp_dedup_all=True, stage=budget_ledger.STAGE2,
                                 total_cap=60, outer_cap=3, **override)
    assert not output.exists()


def test_empty_ledger_initializes_only_with_all_off(tmp_path):
    ledger = tmp_path / "budget.sqlite3"
    ledger.touch()
    opts = {"run_id": "fixture", "stage": budget_ledger.STAGE1, "task": "obp"}
    with pytest.raises(ValueError, match="budget metadata unreadable"):
        budget_ledger.BilevelBudgetLedger(ledger, arm_binding={"arm": "all"}, **opts)
    assert ledger.read_bytes() == b""
    assert budget_ledger.BilevelBudgetLedger(ledger, **opts).snapshot()["total_used"] == 0
    fresh = tmp_path / "fresh.sqlite3"
    budget_ledger.BilevelBudgetLedger(fresh, **opts)
    assert ledger.read_bytes() == fresh.read_bytes()
    with pytest.raises(ValueError, match="budget metadata mismatch"):
        budget_ledger.BilevelBudgetLedger(ledger, **{**opts, "run_id": "other"})
    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"not SQLite")
    with pytest.raises(ValueError, match="budget metadata unreadable"):
        budget_ledger.BilevelBudgetLedger(corrupt, **opts)
    assert corrupt.read_bytes() == b"not SQLite"


@pytest.mark.parametrize("slots, duplicates, expected", [
    (7, 7, 0.70), (8, 1, 0.55), (8, 2, 0.70), (8, 3, 0.70), (8, 4, 0.90),
    (11, 4, 0.55),
])
def test_adaptive_temperature_boundaries_and_window(slots, duplicates, expected):
    assert obp_dedup.adaptive_temperature([True] * duplicates + [False] * (slots - duplicates)) == expected


def test_skeleton_masks_exact_numeric_types_and_preserves_structure():
    original = """\
def score_bins(item_norm, rem_norm):
    left = np.where(item_norm >= -4.5, True, False)
    right = rem_norm + 9
    left = left + right
    return left * (item_norm + rem_norm)
"""
    canonical = """\
def score_bins(item_norm, rem_norm):
    v0 = np.where(item_norm >= -0, True, False)
    v1 = rem_norm + 0
    v0 = v0 + v1
    return v0 * (item_norm + rem_norm)
"""
    expected = hashlib.sha256(ast.dump(ast.parse(canonical), include_attributes=False).encode("utf-8")).hexdigest()
    digest, summary = obp_dedup.skeleton(original)
    assert digest == expected
    assert all(token in summary for token in ("item_norm", "rem_norm", "np.where", "True", "-0"))
    variant = original.replace("left", "weight").replace("right", "candidate").replace("4.5", "2").replace("9", "6.0")
    assert obp_dedup.skeleton(variant)[0] == digest
    for altered in (
        original.replace("True", "1"), original.replace(">= -4.5", ">= 4.5"),
        original.replace("item_norm + rem_norm", "rem_norm + item_norm"),
        original.replace("left * (item_norm + rem_norm)", "left"),
        original.replace("np.where", "np.maximum"), original.replace("score_bins", "f"),
    ):
        assert obp_dedup.skeleton(altered)[0] != digest


def test_skeleton_visits_assignment_rhs_before_binding_target():
    # A self-reference on the first RHS is parseable but deliberately fails the
    # program validator. It makes traversal order observable in the AST helper.
    source = "def f(feature):\n    result = result + 5\n    return result + feature\n"
    expected = "def f(feature):\n    v0 = result + 0\n    return v0 + feature\n"
    wanted = hashlib.sha256(ast.dump(ast.parse(expected), include_attributes=False).encode("utf-8")).hexdigest()
    assert obp_dedup.skeleton(source)[0] == wanted


def test_skeleton_renames_validator_admitted_builtin_shadow():
    args = ", ".join(outer.hook_signatures("online_bin_packing")["score_bins"])
    template = f"def score_bins({args}):\n    {{name}} = item_norm\n    return {{name}}\n"
    shadow = outer._normalize_program("online_bin_packing", template.format(name="sum"))
    local = outer._normalize_program("online_bin_packing", template.format(name="tmp"))
    assert obp_dedup.skeleton(shadow)[0] == obp_dedup.skeleton(local)[0]


def test_diversity_prefers_structures_then_backfills_with_stable_ties():
    rows = [
        {"program_sha256": digest, "program": f"def score_bins(x): return x {operator} {slot + 1}",
         "dev_metrics": {"score": 1, "max_over_bf_deficit": 0, "shift_safety_regression": shift},
         "first_charged_b": slot}
        for digest, operator, shift, slot in (
            ("b", "+", 0, 0), ("a", "+", 0, 0), ("c", "-", 0, 2),
            ("d", "*", 0, 3), ("e", "-", 1, 1), ("f", "+", 0, 1),
        )
    ]
    incumbent = min(rows, key=lambda row: outer._rank(row["dev_metrics"]))
    assert incumbent["program_sha256"] == "b"
    for ordering in (rows, list(reversed(rows))):
        selected = obp_dedup.select_parents(ordering, first_charged_b=lambda row: row["first_charged_b"])
        assert [entry["program_sha256"] for entry in selected] == ["a", "c", "d", "b"]
