"""Check the frozen comparison's measurement and identical-state contracts."""

import json
from contextlib import closing
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from agent_skill_loop.bilevel_v3 import task_adapters as adapters
from agent_skill_loop.bilevel_v3.solver_spaces import validate_solver_config
from agent_skill_loop.interface_design import cvrp_sisr_v2 as cvrp
from agent_skill_loop.interface_design import obp_v2 as obp
from agent_skill_loop.interface_design import tsp_v2 as tsp


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def protocol():
    path = ROOT / "experiments/unified_i1_i2/wave1/preregistration_protocol.json"
    return json.loads(path.read_text(encoding="utf-8"))


def config(protocol, task, structure):
    task_spec = protocol["two_by_two"]["tasks"][task]
    family = "online_bin_packing" if task == "obp" else task
    return validate_solver_config(family, task_spec[structure])


def feature_bytes(columns, count):
    assert len(columns) == count
    assert all(column.dtype == np.float64 and column.ndim == 1 for column in columns)
    return tuple(column.tobytes() for column in columns)


def test_exact_theory_cli(tmp_path):
    path = tmp_path / "theory.json"
    subprocess.run(
        [sys.executable, str(ROOT / "tools/verify_separability_theory.py"), "--out", str(path)],
        cwd=ROOT, check=True,
    )
    result = json.loads(path.read_text(encoding="utf-8"))
    frozen = ROOT / "experiments/unified_i1_i2/wave2/theory_verification.json"
    assert result == json.loads(frozen.read_text(encoding="utf-8"))
    assert result["passed"] is True
    checks = result["checks"]
    six_cycle = checks["compatible_space"]["chordless_six_cycle"]
    assert six_cycle["cycle_sums"] == [1] and six_cycle["rectangle_differences"] == []
    packing = checks["four_item_online_packing"]
    assert (packing["Gamma"], packing["sequential_loss"], packing["joint_loss"]) == (-2, 3, 2)
    assert checks["compatibility_restriction"]["losses"] == [[3, 3, None], [4, 3, 2]]


@pytest.mark.parametrize("fleet_mode,expected_slack", [("exact_k", .5), ("free_fleet", 0.)])
@pytest.mark.parametrize("prefer_new", [False, True])
def test_cvrp_identical_state_parity(monkeypatch, protocol, fleet_mode, expected_slack, prefer_new):
    # Hold the incumbent and removal fixed while exercising both configured loops.
    positions = np.array([[0, 0], [2, 3], [4, 1], [0, 4], [6, 2], [3, 5]])
    distances = np.linalg.norm(positions[:, None] - positions[None, :], axis=2)
    demands = np.array([0., 1., 1., 1., 1., 1.])
    monkeypatch.setattr(cvrp, "run_cvrp_parallel_merge_static_v1", lambda *a, **k: (
        [[0, 1, 0], [0, 2, 3, 4, 5, 0]], {},
    ))
    monkeypatch.setattr(cvrp.kernels, "local_search", lambda routes, *a, **k: (routes, 0))
    monkeypatch.setattr(adapters, "_intra_two_opt", lambda *a, **k: None)
    insertion_actions = cvrp.kernels.insertion_actions
    recreate = cvrp._recreate
    trace = []
    insertion = []

    def ruin(routes, state, anchor, q, neighbors, matrix, rng):
        valid_nodes = [node for route in routes for node in route]
        trace.append((valid_nodes, anchor, q, state.owner.tobytes(), state.position[1:].tobytes()))
        return [routes[1].copy()], [1], {0}

    def observe_actions(deltas, alive, pending, singleton, loads, radii, weights,
                        depot_radii, count, target, penalty, features, customers, destinations):
        written = insertion_actions(deltas, alive, pending, singleton, loads, radii, weights,
                                    depot_radii, count, target, penalty, features, customers, destinations)
        insertion.extend(zip(pending[customers[:written]].tolist(), destinations[:written].tolist()))
        trace.append((customers[:written].tobytes(), destinations[:written].tobytes()))
        return written

    def observe_recreate(routes, removed, dirty, *args):
        success = recreate(routes, removed, dirty, *args)
        assert success
        trace.append([route.copy() for route in routes])
        return success

    def destroy_score(*columns):
        trace.append(feature_bytes(columns, 10))
        return np.zeros(len(columns[0]))

    def recreate_score(*columns):
        trace.append(feature_bytes(columns, 9))
        assert np.all(columns[8] == expected_slack)
        assert columns[7].tolist() == [0., 1.]
        assert np.all(columns[6] == 0.)
        return columns[7] if prefer_new else np.zeros(len(columns[0]))

    monkeypatch.setattr(cvrp, "_ruin", ruin)
    monkeypatch.setattr(cvrp.kernels, "insertion_actions", observe_actions)
    monkeypatch.setattr(cvrp, "_recreate", observe_recreate)
    hooks = {"score_ruin_nodes": destroy_score, "score_recreate_action": recreate_score}
    captures = []
    for structure in ("m1", "m0"):
        trace.clear()
        insertion.clear()
        adapters.run_cvrp_configured(
            distances, demands, 10., config=config(protocol, "cvrp", structure), program=hooks,
            max_iterations=1, fleet_mode=fleet_mode, target_k=2 if fleet_mode == "exact_k" else None,
            seed=47,
        )
        assert insertion == [(1, 0), (1, 1)]
        assert len(trace) == 5
        assert len(trace[-1]) == (2 if prefer_new else 1)
        assert (trace[-1][-1] == [1]) is prefer_new
        captures.append(trace.copy())
    assert captures[0] == captures[1]


def test_tsp_identical_state_parity(monkeypatch, protocol):
    xy = np.array([[0, 0], [1, 2], [2, 4], [4, 5], [7, 4], [6, 1], [3, 1], [2, 0]])
    distances = np.linalg.norm(xy[:, None] - xy[None, :], axis=2)
    penalize = tsp._penalize
    captures = []
    trace = []

    def observe(hook, columns, left, right, penalties):
        action, signal = penalize(hook, columns, left, right, penalties)
        edges = tuple(zip(left.tolist(), right.tolist()))
        assert tuple(action) == edges[0]
        trace.append((feature_bytes(columns, 8), edges, action))
        return action, signal

    # Both paths must score the same tour and penalty state. Keep descent stationary.
    monkeypatch.setattr(tsp.kernels, "local_search", lambda tour, *a, **k: tour.copy())
    monkeypatch.setattr(tsp, "_penalize", observe)
    for structure in ("m1", "m0"):
        trace.clear()
        adapters.run_tsp_configured(
            distances, lambda *cols: np.zeros_like(cols[0]),
            config=config(protocol, "tsp", structure), template_options={"max_iterations": 3, "seed": 11},
        )
        assert len(trace) == 3
        assert trace[0][0][5] != trace[1][0][5]  # A subsequent identical state has nonzero penalties.
        captures.append(trace.copy())
    assert captures[0] == captures[1]


def test_obp_guard_and_open_aware(protocol):
    capacity = 10
    stream = [1, 5] + [1, 6, 1, 6, 8, 4] * 44
    guarded = config(protocol, "obp", "m0_guard")

    def prefer_empty(*cols):
        return cols[1]

    best_fit, _ = obp.run_obp_v2(iter(stream), capacity, obp.CLASSIC_BEST_FIT_V2)
    actual, info = adapters.run_obp_configured(
        iter(stream), capacity, prefer_empty, config=guarded, capture_merge_sequence=True,
    )
    assert len(actual) == len(stream)
    seen, seen_bf = set(), set()
    for index, (bin_id, bf_id) in enumerate(zip(actual, best_fit, strict=True)):
        seen.add(bin_id)
        seen_bf.add(bf_id)
        assert info["shadow_bf_prefix"][index] == len(seen_bf)
        assert len(seen) <= len(seen_bf) + 2 + len(seen_bf) // 100
    assert len(seen_bf) >= 100
    prefix, _ = adapters.run_obp_configured(iter(stream[:29]), capacity, prefer_empty, config=guarded)
    assert prefix == actual[:29]

    candidates = []

    def prefer_opening(*cols):
        candidates.append(cols[-1].tolist())
        return cols[-1]

    restricted, _ = adapters.run_obp_configured([1, 5], capacity, prefer_opening,
                                                config=config(protocol, "obp", "m1"))
    assert candidates == [[1.], [0.]]
    candidates.clear()
    expanded, _ = adapters.run_obp_configured([1, 5], capacity, prefer_opening,
                                              config=config(protocol, "obp", "m0_open"))
    assert candidates == [[1.], [0., 1.]]
    assert restricted == [0, 0] and expanded == [0, 1]


def test_committed_sample_efficiency():
    from tools import run_unified_sample_efficiency as sample

    tasks = sample.build_summary()["tasks"]
    cvrp_methods = tasks["cvrp"]["methods"]
    assert cvrp_methods["bilevel"]["runs"][0]["trajectory"][1] == pytest.approx(46742.457899236426)
    assert cvrp_methods["eoh"]["runs"][0]["trajectory"][0] == pytest.approx(49195.49213299111)
    assert cvrp_methods["eohs"]["runs"][0]["trajectory"][100] == pytest.approx(48984.106769885206)
    for task, result in tasks.items():
        methods = result["methods"]
        budget = result["budget"]
        for method, summary in methods.items():
            assert len(summary["runs"]) == 3
            for threshold_name in ("tau_primary_classical", "tau_sensitivity_median"):
                threshold = summary["thresholds"][threshold_name]
                assert len(threshold["per_seed"]) == threshold["seed_count"] == 3
                assert threshold["reached_count"] == sum(
                    not run["right_censored"] for run in threshold["per_seed"]
                )
                assert all(run["time_at_cap"] <= budget for run in threshold["per_seed"])
            for slot in result["checkpoints"]:
                stats = summary["checkpoints"][str(slot)]
                if method == "eohs" and slot < budget:
                    assert stats is None
                else:
                    assert stats["n"] == 3 and stats["min"] <= stats["mean"] <= stats["max"]
        for run in methods["bilevel"]["runs"]:
            assert run["trajectory"][0] is None and run["trajectory"][1] is not None
            assert run["ledger"]["charged"] == run["ledger"]["outer"] + run["ledger"]["inner"]
            assert len(run["trajectory"]) == run["ledger"]["charged"] + 1
        for method in ("eoh", "reevo"):
            for run in methods[method]["runs"]:
                assert run["trajectory"][0] is not None
                assert run["ledger"]["charged"] == run["ledger"]["sent"]
                assert len(run["trajectory"]) == run["ledger"]["charged"] + 1
        if task == "obp":
            assert "eohs" not in methods
        else:
            for run in methods["eohs"]["runs"]:
                trajectory = run["trajectory"]
                assert all(value is None for value in trajectory[:-1])
                assert trajectory[-1] is not None


@pytest.mark.parametrize("task", ("cvrp", "tsp", "obp"))
def test_substituted_native_panel_provenance_is_rejected(tmp_path, task):
    from tools import run_unified_sample_efficiency as sample

    seed = sample.SEEDS[0]
    relative = sample._native_source(task, "eoh", seed) / "evolution.json"
    report = json.loads((ROOT / relative).read_bytes())
    if task == "cvrp":
        report["dev_manifest_hash"] = "a" * 64
        expected = "native development panel digest"
    else:
        # Leave the suite ID, vector length, and total unchanged.
        vector = report["incumbent"]["dev_bins_vector" if task == "obp" else "dev_tour_vector"]
        vector[0] += 1
        vector[1] -= 1
        expected = "native development report differs from frozen provenance"
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(ValueError, match=expected):
        sample._load_native_report(tmp_path, task, "eoh", seed)


@pytest.mark.parametrize("task", ("cvrp", "tsp", "obp"))
def test_agreeing_bilevel_panel_substitution_is_rejected(tmp_path, task):
    from tools import run_unified_sample_efficiency as sample

    seed = sample.SEEDS[0]
    path = tmp_path / "experiments/bilevel_v3/stage2" / f"{task}_s{seed}"
    path.mkdir(parents=True)
    for name in ("archive.json", "checkpoint_state.json"):
        (path / name).write_text(json.dumps({"identity": {"dev_suite_sha256": "a" * 64}}), encoding="utf-8")
    with pytest.raises(ValueError, match="bilevel development panel digest"):
        sample._bilevel(tmp_path, task, seed, budget=60)


def test_native_unknown_charged_slot_carries_forward(tmp_path):
    from tools import run_unified_sample_efficiency as sample

    seed = 20261124
    path = tmp_path / sample._native_source("obp", "eoh", seed)
    path.mkdir(parents=True)
    with closing(sqlite3.connect(path / "requests.sqlite3")) as database:
        database.execute("CREATE TABLE budget_requests (idx, purpose, state, sent_at_utc, run_id)")
        database.executemany("INSERT INTO budget_requests VALUES (?, 'mutate', ?, ?, ?)", [
            (2, "response", "sent", path.name),
            (5, "cancelled", None, path.name),
            (8, "unknown", None, path.name),
            (13, "response", "sent", path.name),
        ])
        database.commit()
    report = {
        "status": "complete", "mode": "live", "seed": seed, "dev_suite": "obp_v2_dev_32",
        "request_cap": 3, "api_calls_used": 4, "live_api_calls": 4,
        "request_ledger": {"run_id": path.name, "attempted_requests": 4, "max_requests": 3,
                           "by_state": {"response": 2, "unknown": 1, "cancelled": 1}},
        "events": [{"api_call": slot, "operator": "mutate", "status": "accepted", "dev_total_bins": loss}
                   for slot, loss in [(2, 9), (13, 8)]],
        "starting_program": "initial", "schema_version": "fixture", "template": {}, "dev_elites": [],
        "incumbent": {"dev_total_bins": 8},
    }
    run = sample._native(tmp_path, "obp", "eoh", seed, 3, report,
                         {sample._initial_key(report): (10, path.name)})
    assert run["ledger"]["charged"] == 3
    assert run["ledger"]["sent"] == 2
    assert run["trajectory"] == [10, 9, 9, 8]


def test_watchdog_rejects_late_reply_with_short_worker_elapsed(monkeypatch):
    from tools import run_unified_2x2 as evaluator

    clock = SimpleNamespace(now=0.0)

    class WorkerConnection:
        def send(self, payload):
            assert payload[1]["instance_id"] == "case"

        def recv(self):
            return {"instance_id": "case", "completed": True, "objective": 7,
                    "elapsed_seconds": .9, "diagnostics": {}}

    def late_wait(connections, timeout):
        assert connections == [connection] and timeout == 1.0
        clock.now = 1.01
        return connections

    connection = WorkerConnection()
    pool = evaluator.WatchdogPool(1, 1.0)
    pool.processes[connection] = None
    monkeypatch.setattr(evaluator, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(evaluator, "wait", late_wait)
    [row] = pool.map([("obp", {"instance_id": "case"})])
    assert (row["completed"], row["objective"], row["failure"]) == (False, None, "watchdog_timeout")


def test_paired_statistics_and_holm():
    from tools import run_unified_2x2 as evaluator

    all_zero = evaluator.paired_statistics([3, 5], [2, 3], [9, 7], [8, 5])
    assert all_zero["wilcoxon_p"] == 1.0
    cells = ([4, 8, 7], [3, 6, 7], [7, 9, 10], [4, 5, 4])
    result = evaluator.paired_statistics(*cells)
    assert result["G_nat"]["mean"] == pytest.approx(13 / 3)
    assert result["G_tr"]["mean"] == 1
    assert result["Gamma"]["mean"] == pytest.approx(-10 / 3)
    assert result["I"]["mean"] == pytest.approx(10 / 3)
    assert result["bootstrap_ci_95"] == evaluator.paired_statistics(*cells)["bootstrap_ci_95"]
    assert evaluator.holm_adjust([.04, .01, .03]) == pytest.approx([.06, .03, .06])


@pytest.mark.parametrize("task,count", [("cvrp", 80), ("tsp", 72), ("obp", 96)])
def test_panels_deterministic_and_publicly_disjoint(protocol, task, count):
    from tools import run_unified_2x2 as evaluator

    assert evaluator.load_protocol() == protocol
    first = evaluator.generate_panel(task, protocol)
    second = evaluator.generate_panel(task, protocol)
    fingerprints = [evaluator.panel_fingerprint(task, case) for case in first]
    assert len(set(fingerprints)) == len(first) == count
    assert fingerprints == [evaluator.panel_fingerprint(task, case) for case in second]
    disjointness = evaluator.check_disjointness(task, first, protocol)
    assert disjointness["disjoint"] is True
    assert disjointness["public_commitments_checked"] is True
    assert disjointness["public_commitments_predate_new_panel_seeds"] is True
    assert disjointness["sealed_custody_checked"] is False
    assert disjointness["custody_mode"] == "zero_blind_access_public_commitments_only"
    assert disjointness["sealed_custody_note"] == evaluator.SEALED_CUSTODY_NOTE
    assert disjointness["public_commitments"]["cvrp_m2_blind_120_commitment.json"]["instance_count"] == 120
    assert len(disjointness["public_panels"]) >= len(
        protocol["two_by_two"]["tasks"][task]["existing_fixed_test_manifests"]
    ) + 3  # Public development, selection, and independent generated test.


def test_public_commitment_fingerprints_use_the_git_blob():
    from tools import run_unified_2x2 as evaluator

    name = "cvrp_m2_blind_120_commitment.json"
    path = (evaluator.MANIFESTS / name).relative_to(ROOT).as_posix()
    blob_id = subprocess.check_output(["git", "rev-parse", f"HEAD:{path}"], cwd=ROOT, text=True).strip()
    content = subprocess.check_output(["git", "show", f"HEAD:{path}"], cwd=ROOT)
    metadata = evaluator._public_commitment_metadata()[name]
    assert metadata["git_blob_id"] == blob_id
    assert metadata["content_sha256"] == evaluator._sha(content)


@pytest.mark.parametrize("cli,flag,prefix", (
    ("verify_separability_theory", "--out", ()),
    ("run_unified_sample_efficiency", "--out-dir", ()),
    ("run_unified_2x2", "--out-dir", ()),
    ("run_bilevel_v3", "--output-dir", ("--task", "obp", "--mock")),
    ("run_bilevel_v3", "--write-manifest", ("--task", "obp", "--mock")),
))
def test_wave2_clis_reject_protected_output_before_creating_files(tmp_path, monkeypatch, capsys, cli, flag, prefix):
    from importlib import import_module
    from tools import verify_separability_theory as guard

    repo = tmp_path / "Projects" / "repo"
    monkeypatch.setattr(guard, "REPO", repo)
    main = import_module(f"tools.{cli}").main
    folders = (
        "eoh_frozen", "benchmarks/eohs_v1", "knowledge_store/releases", ".secrets",
        "experiments/quality_upgrade", "experiments/bilevel_v3/stage2", "experiments/unified_i1_i2/wave1",
    )
    for folder in (*(repo / name for name in folders), tmp_path / ".agent_skill_custody"):
        destination = folder / "uncreated" / "output.json"
        with pytest.raises(SystemExit) as error:
            main([*prefix, flag, str(destination)])
        assert error.value.code == 2
        assert "Output cannot be written" in capsys.readouterr().err
        assert not destination.parent.exists()


@pytest.mark.parametrize("artifact", ("cell", "two_by_two_summary.json", "interaction_effects.pdf", "interaction_effects.svg"))
def test_two_by_two_rejects_derived_alias_before_any_output(tmp_path, monkeypatch, capsys, artifact):
    from tools import run_unified_2x2 as evaluator, verify_separability_theory as guard

    repo = tmp_path / "repo"
    protected = repo / "experiments/unified_i1_i2/wave1"
    protected.mkdir(parents=True)
    monkeypatch.setattr(guard, "REPO", repo)
    output = tmp_path / "output"
    if artifact == "cell":
        alias = output / "cells/smoke/obp/primary"
        alias.parent.mkdir(parents=True)
        if os.name == "nt":
            from _winapi import CreateJunction
            CreateJunction(str(protected), str(alias))
        else:
            alias.symlink_to(protected, target_is_directory=True)
    else:
        # File symlinks need extra privileges on Windows. Model their resolved destination.
        resolve = Path.resolve
        monkeypatch.setattr(Path, "resolve", lambda path, *args, **kwargs: (
            protected / artifact if path == output / artifact else resolve(path, *args, **kwargs)
        ))
    monkeypatch.setattr(evaluator, "WatchdogPool", lambda *_: pytest.fail("evaluation started before preflight"))
    with pytest.raises(SystemExit) as error:
        evaluator.main(["--tasks", "obp", "--suite-scope", "smoke", "--out-dir", str(output)])
    assert error.value.code == 2 and "Output cannot be written" in capsys.readouterr().err
    assert not (output / "two_by_two_summary.json").exists() and not list(protected.iterdir())


def test_two_by_two_protected_font_rejected_before_reader(tmp_path, monkeypatch, capsys):
    from reportlab.pdfbase import ttfonts
    from tools import run_unified_2x2 as evaluator

    repo = tmp_path / "home" / "Projects" / "repo"
    monkeypatch.setattr(evaluator, "REPO", repo)
    monkeypatch.setattr(ttfonts, "TTFont", lambda *_: pytest.fail("opened protected font"))
    out = tmp_path / "output"
    for root in (repo / ".secrets", tmp_path / "home" / ".agent_skill_custody"):
        with pytest.raises(SystemExit) as error:
            evaluator.main(["--tasks", "obp", "--out-dir", str(out), "--font-path", str(root / "font.ttf")])
        assert error.value.code == 2 and "exported to a public path" in capsys.readouterr().err
    assert not out.exists()


def test_sample_efficiency_rejects_custody_font_before_reading(tmp_path, monkeypatch, capsys):
    from reportlab.pdfbase import ttfonts
    from tools import run_unified_sample_efficiency as sample

    repo = tmp_path / "Projects" / "repo"
    monkeypatch.setattr(sample, "ROOT", repo)
    monkeypatch.setattr(sample, "build_summary", lambda: pytest.fail("read experiment inputs before font validation"))
    monkeypatch.setattr(ttfonts, "TTFont", lambda *_: pytest.fail("opened protected font"))
    output = tmp_path / "out"
    for root in (repo / ".secrets", tmp_path / ".agent_skill_custody"):
        with pytest.raises(SystemExit) as error:
            sample.main(["--out-dir", str(output), "--font", str(root / "font.ttf")])
        assert error.value.code == 2 and "exported to a public path" in capsys.readouterr().err
    assert not output.exists()


def test_mux_rejects_duplicate_ids_and_aliased_directories(tmp_path, capsys):
    from tools import run_bilevel_v3 as runner

    options = ["--task", "obp", "--mock", "--output-dir", str(tmp_path)]
    args = runner._parser().parse_args(options)
    with pytest.raises(ValueError, match="pairwise distinct"):
        runner.build_mux_manifest(args, [1, 1])
    real, alias = tmp_path / "obp_s1", tmp_path / "obp_s2"
    real.mkdir()
    if os.name == "nt":
        from _winapi import CreateJunction
        CreateJunction(str(real), str(alias))
    else:
        alias.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="pairwise distinct"):
        runner.build_mux_manifest(args, [1, 2])
    manifest = tmp_path / "mux.json"
    with pytest.raises(SystemExit) as error:
        runner.main([*options, "--seed", "1", "--seed", "2", "--write-manifest", str(manifest)])
    assert error.value.code == 2 and "pairwise distinct" in capsys.readouterr().err
    assert not manifest.exists()


def test_output_guard_rejects_hard_link_without_overwriting(tmp_path, capsys):
    from tools import verify_separability_theory as theory

    original, alias = tmp_path / "original.json", tmp_path / "alias.json"
    original.write_bytes(b"frozen")
    os.link(original, alias)
    with pytest.raises(SystemExit) as error:
        theory.main(["--out", str(alias)])
    assert error.value.code == 2 and "Output cannot overwrite multiply hard-linked file" in capsys.readouterr().err
    assert original.read_bytes() == alias.read_bytes() == b"frozen"
    assert alias.samefile(original)


def test_optional_custody_attestation_cli(tmp_path, monkeypatch, protocol):
    from tools import run_unified_2x2 as evaluator

    task = "obp"
    panel = evaluator.generate_panel(task, protocol)
    commitments = evaluator._public_commitment_metadata()
    valid = {
        "task": task, "panel_digest_sha256": evaluator._sha(evaluator._packed(panel)),
        "generator_version": evaluator.PANEL_GENERATOR_VERSION, "disjoint": True,
        "commitments": {
            name: {field: metadata[field] for field in ("committed_on", "created_at", "git_blob_id", "content_sha256")}
            for name, metadata in commitments.items()
        },
    }
    monkeypatch.setattr(evaluator, "WatchdogPool", lambda *_: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(evaluator, "_figure_font", lambda _: None)
    monkeypatch.setattr(evaluator, "_plot_summary", lambda *args, **kwargs: None)
    monkeypatch.setattr(evaluator, "_panel_report", lambda task, name, suite, check, *_: {
        "panel": name, "panel_role": "primary" if name == "primary" else "fixed_reassessment",
        "disjointness": check,
    })
    attestation = tmp_path / "attestation.json"
    attestation.write_text(json.dumps(valid), encoding="utf-8")
    out = tmp_path / "out"
    argv = ["--tasks", task, "--out-dir", str(out)]
    assert evaluator.main([*argv, "--custody-attestation", str(attestation)]) == 0
    summary = out / "two_by_two_summary.json"
    check = json.loads(summary.read_bytes())["panels"][0]["disjointness"]
    assert check["custody_attestation_validated"] is True and check["sealed_custody_checked"] is False
    assert check["custody_mode"] == "external_custody_attestation"
    for scope in ("primary", "all"):
        assert evaluator.main([*argv, "--suite-scope", scope]) == 0
        check = json.loads(summary.read_bytes())["panels"][0]["disjointness"]
        assert check["custody_mode"] == "zero_blind_access_public_commitments_only"
    stale_name = next(iter(commitments))
    valid_commitment = valid["commitments"][stale_name]
    altered_commitments = [
        {**valid["commitments"], stale_name: {**valid_commitment, field: value}}
        for field, value in (("committed_on", "1900-01-01"), ("git_blob_id", "0" * 40), ("content_sha256", "0" * 64))
    ]
    prior_summary = summary.read_bytes()
    for invalid in (
        {"task": "tsp"}, {"panel_digest_sha256": "a" * 64}, {"generator_version": "old"},
        {"disjoint": False}, {"disjoint": 1}, {"commitments": {}},
        *({"commitments": altered} for altered in altered_commitments),
    ):
        attestation.write_text(json.dumps({**valid, **invalid}), encoding="utf-8")
        with pytest.raises(ValueError, match="Custody attestation"):
            evaluator.main([*argv, "--custody-attestation", str(attestation)])
        assert summary.read_bytes() == prior_summary
    attestation.write_text(json.dumps({key: value for key, value in valid.items() if key != "disjoint"}),
                           encoding="utf-8")
    with pytest.raises(ValueError, match="Custody attestation"):
        evaluator.main([*argv, "--custody-attestation", str(attestation)])
    for folder in (ROOT / ".secrets", ROOT.parents[1] / ".agent_skill_custody"):
        with pytest.raises(ValueError, match="exported to a public path"):
            evaluator._load_attestations(folder / "attestation.json", [task])


def test_two_by_two_smoke_cli(tmp_path):
    out_dir = tmp_path / "smoke"
    subprocess.run(
        [sys.executable, str(ROOT / "tools/run_unified_2x2.py"), "--suite-scope", "smoke",
         "--tasks", "cvrp,tsp,obp", "--workers", "2", "--out-dir", str(out_dir)],
        cwd=ROOT, check=True,
    )
    result = json.loads((out_dir / "two_by_two_summary.json").read_text(encoding="utf-8"))
    assert result["suite_scope"] == "smoke"
    panels = {panel["task"]: panel for panel in result["panels"]}
    assert set(panels) == {"cvrp", "tsp", "obp"}
    for task, expected_contrasts in (("cvrp", 8), ("tsp", 4), ("obp", 8)):
        panel = panels[task]
        assert panel["disjointness"]["disjoint"] is True
        assert len(panel["contrasts"]) == expected_contrasts
        for contrast in panel["contrasts"]:
            assert contrast["subsets"]["overall"]["n"] == 2
            assert contrast["subsets"]["common_completed"]["n"] == 2
            if task == "cvrp":
                assert contrast["treatment_attribution"] == "configuration_contrast_including_recreate_fail_control_flow"
        if task == "cvrp":
            for cell in panel["cells"]:
                expected = {row["instance_id"]: row["diagnostics"]["recreate_fail_count"] for row in cell["rows"]}
                assert cell["recreate_fail_count_complete"] is True
                assert cell["recreate_fail_count"] == sum(expected.values())
                assert cell["recreate_fail_count_by_instance"] == expected
    assert list(out_dir.glob("*.svg")) and list(out_dir.glob("*.pdf"))
