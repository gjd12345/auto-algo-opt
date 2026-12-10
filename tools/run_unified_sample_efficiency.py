#!/usr/bin/env python3
"""Reconstruct the preregistered development-loss curves without calling a model."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
from statistics import mean, median
import sys


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.verify_separability_theory import guard_output_path
from agent_skill_loop.path_guards import validate_public_input_path
from agent_skill_loop.bilevel_v3.outer_orchestrator import archive_sha256 as canonical_sha256, load_dev_suite

EXPERIMENT = Path("experiments/unified_i1_i2")
PROTOCOL = EXPERIMENT / "wave1/preregistration_protocol.json"
SEEDS = (20261124, 20261125, 20261126)
TASKS = {
    "cvrp": ("车辆路径", "路线总长", "cvrp_v2_dev_30", 30),
    "tsp": ("旅行商", "环路总长", "tsp_m31_dev_36", 36),
    "obp": ("在线装箱", "用箱总数", "obp_v2_dev_32", 32),
}
# The Stage 2 identity digests cover the registered suites, including ordered instances.
BILEVEL_DEV_SHA256 = {
    "cvrp": "ecac8a204d5c56645583b78827b4a6789c32b4ce7be5a8e1fc1447e4f2bb3317",
    "tsp": "f25c1ae4edfcbdf11ad418b1d33d13597afbf229300992dafa77e2249c76b565",
    "obp": "c4020fa3a788d9a9a03eba0848a89f8da52cfd57abc9958001c54518449107aa",
}
CVRP_NATIVE_DEV_MANIFEST_SHA256 = "d4af030edab49d8ed3aaacd9833519b5011029443d5ddaffac580e98b9713b13"
# Historical TSP/OBP reports lack panel digests. Pin the original reports in SEEDS order,
# hashing their LF-normalized bytes so Git checkout settings do not affect the check.
NATIVE_REPORT_SHA256 = {
    ("tsp", "eoh"): (
        "1a6bf458e17f2203d2f105ed7e42e5387c090bced55a0eee720e3480ab6792ca",
        "5bb354c5e98b5cec2ec96bc3c3a7e146fc38784be18e63bf3422e6ed1165596e",
        "9dbd6e8c20feac608554f71654f2bc064c73bd38872f34ed8a9ea689f3beda3b",
    ),
    ("tsp", "reevo"): (
        "fd3b14ece65f5639d4702c33f698f66dd8107b107d0d663ffc8a140a49246668",
        "6fa9ba18db37ce92b738ab15c2c1be1952d86befc6af2d2a50db605ffeb80376",
        "4fe9ff4e4b49fb57017f94a62d25b5497a9e2bbe0bfc1bd670cf0b9f7d9e7172",
    ),
    ("tsp", "eohs"): (
        "d6db2fd837536104c120d5f53f7edcdb58d13a24dc4bf48878f08ca8c147898c",
        "f7f515b5bba539db4e9d31444493ec0e435e78e1f6c1640f16e0d4743360ba2b",
        "da97663763849986c099f531f98de74b3b4cb7d36c0ad54fb410ee364943ddff",
    ),
    ("obp", "eoh"): (
        "8234aa1ea3c066e91ed6aa7ca06cf018dbf5db25d74ccc1840656d3d7aa34e56",
        "755b28bbc765c910698ac2de260426666954a0b61330ddd148a44df3a5c62622",
        "40e62daa0fb2c00e634cbd9c1c05bcae218bc9291a653eb6ec3fdd280b4cc87c",
    ),
    ("obp", "reevo"): (
        "b0478bfde90d4e36cd8d6118ce94bc7db14cd7a98b1334f308d784292f2336c0",
        "d19f13f943808680f6277180f569962a71c91f3287b42c127cc00168859b2d58",
        "1431d84f32aa6d3f10bd3547a53d00507cb50d9e17d5cd0bb8c8335ba968d5a7",
    ),
}
METHODS = {
    "bilevel": ("双层协同演化", "#007575", None),
    "eoh": ("启发式规则演化", "#305790", (4, 2)),
    "reevo": ("反思式规则演化", "#9A512D", (2, 2)),
    "eohs": ("组合式规则演化", "#754A91", None),
}
THRESHOLDS = {
    "tau_primary_classical": ("经典方法阈值", (6, 3)),
    "tau_sensitivity_median": ("方法中位数阈值", (1, 3)),
}
BAND_OPACITY = 0.13


def _json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _read_ledger(path, query, parameters=()):
    wal = path.with_name(path.name + "-wal")
    _require(not wal.exists() or wal.stat().st_size == 0,
             f"{path}: immutable SQLite cannot include a nonempty WAL")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1",
                                 uri=True)) as connection:
        return connection.execute(query, parameters).fetchall()


def _equal_loss(first, second):
    return math.isclose(first, second, rel_tol=1e-12, abs_tol=1e-9)


def _loss(metrics, key="score"):
    value = float(metrics[key])
    _require(math.isfinite(value), f"nonfinite development loss: {value}")
    return value


def _best_so_far(updates, budget, start):
    trajectory = [None] * (budget + 1)
    _require(bool(updates.get(start)), f"missing first observed loss at b={start}")
    best = math.inf
    for slot in range(start, budget + 1):
        best = min((best, *updates.get(slot, ())))
        trajectory[slot] = best
    return trajectory


def _bilevel(root, task, seed, budget):
    path = Path("experiments/bilevel_v3/stage2") / f"{task}_s{seed}"
    snapshot = _json(root / path / "checkpoint_state.json")
    archive = _json(root / path / "archive.json")
    _require(snapshot["identity"].get("dev_suite_sha256") == BILEVEL_DEV_SHA256[task]
             and archive["identity"].get("dev_suite_sha256") == BILEVEL_DEV_SHA256[task],
             f"{path}: bilevel development panel digest differs from the registered suite")
    rows = _read_ledger(root / path / "budget.sqlite3", """
        SELECT slot_index, kind, purpose, state, sent_at
        FROM attempts ORDER BY slot_index
    """)
    charged = [row for row in rows if row[3] != "cancelled"]
    ranks = {row[0]: index for index, row in enumerate(charged, start=1)}
    by_slot = {row[0]: row for row in charged}
    counts = Counter(row[1] for row in charged)
    reported = snapshot["budget"]
    _require(len(charged) == reported["total_used"] == reported["total_cap"] == budget
             and counts == {"outer": reported["outer_used"], "inner": reported["inner_used"]}
             and counts.total() == len(charged),
             f"{path}: outer/inner ledger counts disagree with checkpoint or protocol")
    _require(snapshot["search_complete"] and snapshot["pending_call"] is None
             and all(row[3] not in {"reserved", "sent"} for row in charged),
             f"{path}: search has unsettled calls")
    _require(all(row[4] is None for row in rows if row[3] == "cancelled"),
             f"{path}: a sent call was marked cancelled")
    _require(snapshot["identity"] == archive["identity"]
             and archive["identity"]["seed"] == seed
             and archive["identity"]["task"] == ("online_bin_packing" if task == "obp" else task)
             and not archive["identity"]["mock"]
             and snapshot["archive"] == archive["entries"]
             and snapshot["sh"] == archive["sh"],
             f"{path}: checkpoint and archive identities or evaluations disagree")

    applied = {event["attempt"]: event for event in snapshot["events"]
               if event["event"] == "request_applied"}
    _require(set(applied) <= ranks.keys()
             and all(row[0] in applied or row[3] == "unknown" for row in charged)
             and all(by_slot[slot][2:4] == (event["purpose"], event["transport_status"])
                     for slot, event in applied.items()),
             f"{path}: applied events disagree with charged request slots")
    cold_start = [ranks[slot] for slot, event in applied.items()
                  if event["purpose"].startswith("outer_cold_start")
                  and event["result"] == "proposals_ready"]
    _require(len(cold_start) == 1 and cold_start[0] == 1,
             f"{path}: expected completed cold-start screening at b=1")

    full_panel_count = TASKS[task][3]
    first = {row["solver_config"]["config_id"]: _loss(row["dev_metrics"])
             for row in snapshot["sh"]["r2"] if "dev_metrics" in row}
    initial_archive = {
        entry["solver_config"]["config_id"]: _loss(entry["dev_metrics"])
        for entry in archive["entries"]
        if entry["generation_meta"]["source"] == "successive_halving"
    }
    _require(first == initial_archive, f"{path}: round-two screening and initial archive disagree")
    updates = defaultdict(list, {cold_start[0]: list(first.values())})
    history = {row["attempt"]: row for row in snapshot["history"]}
    _require(len(history) == len(snapshot["history"])
             and set(history) <= {slot for slot, row in by_slot.items() if row[1] == "inner"}
             and all(slot in history for slot in applied if by_slot[slot][1] == "inner"),
             f"{path}: inner history and charged requests disagree")
    switches = {(event["attempt"], event["config_id"]): event for event in snapshot["events"]
                if event["event"] == "config_switched"}
    for (slot, _), event in switches.items():
        _require(slot in applied and by_slot[slot][1] == "outer"
                 and event["quick_check_metrics"]["instance_count"] == full_panel_count,
                 f"{path}: accepted structure switch has no full-fidelity outer call")
        updates[ranks[slot]].append(_loss(event["quick_check_metrics"]))
    archived_inner = set()
    for entry in archive["entries"]:
        metrics = entry["dev_metrics"]
        meta = entry["generation_meta"]
        _require(metrics["instance_count"] == full_panel_count,
                 f"{path}: archive contains a non-full-fidelity evaluation")
        if meta["source"] == "successive_halving":
            continue
        slot = meta["attempt"]
        _require(slot in ranks, f"{path}: archive references an uncharged slot")
        score = _loss(metrics)
        if meta["source"] == "config_switch":
            event = switches.get((slot, entry["solver_config"]["config_id"]))
            _require(event is not None and _equal_loss(score, _loss(event["quick_check_metrics"])),
                     f"{path}: archived switch score differs from its accepted event")
        else:
            _require(slot in history and slot not in archived_inner
                     and by_slot[slot][2] == meta["source"]
                     and history[slot]["status"] == "ok"
                     and _equal_loss(score, _loss(history[slot])),
                     f"{path}: archived inner score differs from its evaluated event")
            archived_inner.add(slot)
            updates[ranks[slot]].append(score)
    _require(archived_inner == {slot for slot, row in history.items() if row["status"] == "ok"},
             f"{path}: valid inner history rows are missing from the archive")
    trajectory = _best_so_far(updates, budget, 1)
    _require(_equal_loss(trajectory[-1], min(_loss(row["dev_metrics"])
                                             for row in archive["entries"])),
             f"{path}: reconstructed endpoint differs from the full-fidelity archive")
    return {
        "seed": seed, "trajectory": trajectory, "first_observed_b": 1,
        "ledger": {"charged": len(charged), "outer": counts["outer"], "inner": counts["inner"],
                   "sent": sum(row[4] is not None for row in charged),
                   "states": dict(Counter(row[3] for row in rows))},
        "accepted_switches": len(switches),
        "full_fidelity_evaluations": len(archive["entries"]),
        "dev_suite_sha256": archive["identity"]["dev_suite_sha256"],
        "source_directory": path.as_posix(),
    }


def _native_source(task, method, seed):
    return (Path("experiments/quality_v2") / f"{task}_live/live"
            / f"native_{method}_{task}_s{seed}")


def _load_native_report(root, task, method, seed):
    path = root / _native_source(task, method, seed) / "evolution.json"
    data = path.read_bytes()
    report = json.loads(data)
    _require(report.get("dev_suite") == TASKS[task][2] and report.get("seed") == seed
             and report.get("method") == f"native_{method}_{task}"
             and report.get("schema_version") == f"{task}-v2-evolution/v1",
             f"{path}: unexpected native report provenance or development suite")
    if task == "cvrp":
        _require(report.get("dev_manifest_hash") == CVRP_NATIVE_DEV_MANIFEST_SHA256,
                 f"{path}: native development panel digest differs from the registered suite")
    else:
        expected = NATIVE_REPORT_SHA256[task, method][SEEDS.index(seed)]
        _require(hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest() == expected,
                 f"{path}: native development report differs from frozen provenance")
    vector = "dev_bins_vector" if task == "obp" else "dev_tour_vector"
    entries = [report["incumbent"], *report["dev_elites"], *report.get("portfolio_members", [])]
    _require(all(len(entry.get(vector, [])) == TASKS[task][3] for entry in entries),
             f"{path}: native report scores do not cover the registered development instances")
    return report


def _initial_key(report):
    # An initial elite can be displaced. Reuse only the same logged initial
    # program, interface, evaluation panel and iteration allocation.
    return (report["starting_program"], report["schema_version"],
            json.dumps(report["template"], sort_keys=True),
            report["dev_suite"], report.get("dev_manifest_hash"),
            report.get("dev_iterations"), report.get("action_space"))


def _initial_scores(native_reports, score_key):
    initial_scores = {}
    for (_, seed), report in native_reports.items():
        elites = [*report["dev_elites"], report["incumbent"]]
        for elite in (entry for entry in elites if entry["request"] == 0):
            _require(elite["program"].strip() == report["starting_program"].strip(),
                     f"native seed {seed}: initial elite source differs from starting program")
            key = _initial_key(report)
            score = _loss(elite, score_key)
            if key in initial_scores:
                _require(_equal_loss(score, initial_scores[key][0]),
                         f"native seed {seed}: identical initial program/panel gives different loss")
            else:
                initial_scores[key] = (score, report["request_ledger"]["run_id"])
    return initial_scores


def _portfolio(report, task, path):
    members = report["portfolio_members"]
    vectors = [member["dev_tour_vector"] for member in members]
    _require(len(vectors) == 3 and all(len(vector) == TASKS[task][3] for vector in vectors),
             f"{path}: expected three complete portfolio member vectors")
    _require(all(math.isfinite(value) for vector in vectors for value in vector)
             and all(_equal_loss(math.fsum(vector), _loss(member, "dev_total_tour"))
                     for member, vector in zip(members, vectors, strict=True)),
             f"{path}: portfolio member vectors and totals disagree")
    recomputed = math.fsum(map(min, zip(*vectors, strict=True)))
    iterations = [member.get("iterations", 0) for member in members]
    if task == "tsp":
        endpoint = _loss(report, "portfolio_dev_total_tour")
        _require(_equal_loss(recomputed, endpoint) and iterations == [20, 20, 20],
                 f"{path}: reported portfolio endpoint or member allocations disagree")
    else:
        endpoint = recomputed
        _require(iterations == [0, 0, 0], f"{path}: expected static construction per member")
    return endpoint, {"per_instance_minimum_total": recomputed,
                      "member_count": len(members), "member_iterations": iterations}


def _native(root, task, method, seed, budget, report, initial_scores):
    path = _native_source(task, method, seed)
    run_id = path.name
    ledger = report["request_ledger"]
    _require(report["status"] == "complete" and report["mode"] == "live"
             and report["seed"] == seed and ledger["run_id"] == run_id
             and report["dev_suite"] == TASKS[task][2],
             f"{path}: unexpected run identity or development panel")
    rows = _read_ledger(root / path / "requests.sqlite3", """
        SELECT idx, purpose, state, sent_at_utc
        FROM budget_requests WHERE run_id = ? ORDER BY idx
    """, (run_id,))
    states = Counter(row[2] for row in rows)
    charged = [row for row in rows if row[2] != "cancelled"]
    ranks = {row[0]: rank for rank, row in enumerate(charged, start=1)}
    by_slot = {row[0]: row for row in charged}
    _require(len(rows) == ledger["attempted_requests"] == report["api_calls_used"]
             == report["live_api_calls"]  # The live runner records ledger.used, including unknowns.
             and len(charged) == report["request_cap"] == ledger["max_requests"] == budget
             and states == ledger["by_state"] and all(row[2] not in {"reserved", "sent"} for row in rows)
             and all(row[3] is None for row in rows if row[2] == "cancelled"),
             f"{path}: charged requests disagree with evolution report or protocol")
    events = {event["api_call"]: event for event in report["events"]}
    _require(len(events) == len(report["events"]) and events.keys() <= ranks.keys()
             and all(row[2] == "unknown" or row[0] in events for row in charged)
             and all(event["operator"] == by_slot[slot][1] for slot, event in events.items()),
             f"{path}: evolution events disagree with charged request slots")
    run = {
        "seed": seed,
        "ledger": {"charged": len(charged), "sent": sum(row[3] is not None for row in charged),
                   "states": dict(states)},
        "source_directory": path.as_posix(), "dev_suite": report["dev_suite"],
        "dev_manifest_hash": report.get("dev_manifest_hash"),
    }
    if method == "eohs":
        endpoint, diagnostics = _portfolio(report, task, path)
        run.update(first_observed_b=budget, trajectory=[None] * budget + [endpoint],
                   portfolio=diagnostics)
    else:
        score_key = "dev_total_bins" if task == "obp" else "dev_total_tour"
        key = _initial_key(report)
        _require(key in initial_scores, f"{path}: no verified zero-call score for initial program")
        initial, source_run = initial_scores[key]
        if any(entry["request"] == 0 for entry in report["dev_elites"]):
            source_run = run_id
        updates = {0: [initial], **{ranks[slot]: [_loss(event, score_key)]
                                    for slot, event in events.items()
                                    if event["status"] == "accepted"}}
        trajectory = _best_so_far(updates, budget, 0)
        _require(_equal_loss(trajectory[-1], _loss(report["incumbent"], score_key)),
                 f"{path}: final accepted best loss and incumbent disagree")
        run.update(first_observed_b=0, trajectory=trajectory, initial_score_source_run=source_run)
    return run


def _range(values):
    if not values:
        return None
    return {"mean": mean(values), "min": min(values), "max": max(values), "n": len(values)}


def _threshold(runs, tau, budget, endpoint_only):
    per_seed = []
    for run in runs:
        first = next((slot for slot, loss in enumerate(run["trajectory"])
                      if loss is not None and loss <= tau), None)
        per_seed.append({
            "seed": run["seed"], "first_observed_b": first,
            "b_tau": None if endpoint_only else first,
            "time_at_cap": budget if first is None else first,
            "right_censored": first is None,
            "earlier_hit_unobserved": endpoint_only,
        })
    capped = [run["time_at_cap"] for run in per_seed]
    return {
        "tau": tau, "reached_count": sum(not run["right_censored"] for run in per_seed),
        "reach_rate": mean(not run["right_censored"] for run in per_seed),
        "seed_count": len(per_seed), "censored_mean": mean(capped),
        "censored_median": median(capped), "per_seed": per_seed,
        "estimand": "first_observed_endpoint_only" if endpoint_only else "first_reaching_call",
    }


def build_summary(root=ROOT):
    """Return three-task results from the frozen development-run artifacts."""
    root = Path(root).resolve()
    protocol = _json(root / PROTOCOL)["sample_efficiency"]
    _require(protocol["eohs_intermediate_policy"] == "endpoint_b_equals_B_only_no_backfill"
             and protocol["obp_eohs_policy"] == "omitted_no_committed_live_run",
             "unrecognized development trajectory policy")
    tasks = {}
    for task, settings in protocol["tasks"].items():
        registered = load_dev_suite(task)
        _require(registered["suite_id"] == TASKS[task][2] and len(registered["instances"]) == TASKS[task][3]
                 and canonical_sha256(registered) == BILEVEL_DEV_SHA256[task],
                 f"{task}: registered development suite differs from frozen provenance")
        budget = settings["budget"]
        checkpoints = settings["checkpoints"]
        _require(budget > 0 and budget % 4 == 0 and checkpoints == [budget * i // 4 for i in range(1, 5)],
                 f"{task}: preregistered checkpoints do not divide the budget into quarters")
        native_methods = ("eoh", "reevo") if task == "obp" else ("eoh", "reevo", "eohs")
        reports = {(method, seed): _load_native_report(root, task, method, seed)
                   for method in native_methods for seed in SEEDS}
        initial_scores = _initial_scores(
            {key: report for key, report in reports.items() if key[0] != "eohs"},
            "dev_total_bins" if task == "obp" else "dev_total_tour",
        )
        runs = {"bilevel": [_bilevel(root, task, seed, budget) for seed in SEEDS]}
        for method in native_methods:
            runs[method] = [_native(root, task, method, seed, budget, reports[(method, seed)],
                                    initial_scores) for seed in SEEDS]
        methods = {}
        thresholds = {name: settings[name] for name in THRESHOLDS}
        for method, series in runs.items():
            methods[method] = {
                "runs": series,
                "checkpoints": {
                    str(slot): _range([run["trajectory"][slot] for run in series
                                       if run["trajectory"][slot] is not None])
                    for slot in checkpoints
                },
                "thresholds": {name: _threshold(series, value, budget, method == "eohs")
                               for name, value in thresholds.items()},
            }
        tasks[task] = {
            "budget": budget, "checkpoints": checkpoints, "thresholds": thresholds, "methods": methods,
            "omissions": {"eohs": "无同开发面板、同请求预算的已提交现场运行。"} if task == "obp" else {},
            "dev_instance_count": TASKS[task][3], "loss_label": TASKS[task][1],
        }
    return {
        "schema_version": "unified_sample_efficiency_v1", "protocol": PROTOCOL.as_posix(),
        "comparison": protocol["comparison_claim"], "seeds": list(SEEDS), "tasks": tasks,
        "trajectory_index": "charged_call_count",
        "censoring": "Summary mean/median use min(B_tau, B), with censor status retained per seed. "
                     "For the portfolio, B is the only observation; any earlier first-hit time is unknown.",
        "comparison_scope": "End-to-end by charged calls; solver computation and scoring interface vary by method.",
    }


def _plot_font(path):
    if path is not None:
        return validate_public_input_path(path, repo=ROOT)
    windows_fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    candidates = (
        windows_fonts / "msyh.ttc",
        windows_fonts / "simhei.ttf",
        Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
    )
    for candidate in candidates:
        candidate = validate_public_input_path(candidate, repo=ROOT)
        if candidate.is_file():
            return candidate
    raise ValueError("Provide a Chinese TrueType font with --font.")


def _step(points):
    vertices = [points[0]]
    for (_, previous), (slot, value) in zip(points, points[1:]):
        vertices.extend(((slot, previous), (slot, value)))
    return vertices


def _plot_panel(drawing, left, base, width, task, data, font):
    from reportlab.graphics.shapes import Circle, Line, Polygon, PolyLine, String
    from reportlab.lib.colors import HexColor

    ink = HexColor("#243447")
    faint = HexColor("#DCE4EA")
    muted = HexColor("#586779")
    title, unit, _, _ = TASKS[task]
    budget = data["budget"]
    grid_left, plot_width, height = left + 58, width - 80, 176
    values = [loss for method in data["methods"].values() for run in method["runs"]
              for loss in run["trajectory"] if loss is not None]
    values.extend(data["thresholds"].values())
    vmin, vmax = min(values), max(values)
    span = max(vmax - vmin, 1.0)
    floor, ceiling = vmin - 0.09 * span, vmax + 0.09 * span
    preliminary_tick = span / 5
    tick_order = 10 ** math.floor(math.log10(preliminary_tick))
    tick = min(choice * tick_order for choice in (1, 2, 5, 10)
               if choice * tick_order >= preliminary_tick)
    y_ticks = [index * tick for index in range(math.ceil(floor / tick),
                                               math.floor(ceiling / tick) + 1)]

    def x(slot):
        return grid_left + (slot / budget) * plot_width

    def y(value):
        return base + ((value - floor) / (ceiling - floor)) * height

    def label(position_x, position_y, value, size=8, anchor="start", color=ink):
        drawing.add(String(position_x, position_y, value, textAnchor=anchor, fontName=font,
                           fontSize=size, fillColor=color))

    def plot(points, **style):
        drawing.add(PolyLine([point for slot, value in points for point in (x(slot), y(value))],
                             **style))

    label(left + 6, base + height + 34, title, 13)
    label(left + 6, base + height + 15, unit, 8, color=muted)
    for value in y_ticks:
        axis_value = f"{value:,.0f}" if tick >= 1 else f"{value:,.1f}"
        label(grid_left - 7, y(value) - 3, axis_value, 8, "end", muted)
        drawing.add(Line(grid_left, y(value), x(budget), y(value), strokeColor=faint, strokeWidth=0.5))
    for slot in [0, *data["checkpoints"]]:
        label(x(slot), base - 14, str(slot), 8, "middle", muted)
        drawing.add(Line(x(slot), base - 3, x(slot), base, strokeColor=muted, strokeWidth=0.5))
    drawing.add(Line(grid_left, base, x(budget), base, strokeColor=muted, strokeWidth=0.7))
    drawing.add(Line(grid_left, base, grid_left, base + height, strokeColor=muted, strokeWidth=0.7))
    label((grid_left + x(budget)) / 2, base - 31, "累计计费调用次数", 9, "middle")

    for name, method in data["methods"].items():
        _, hex_color, dash = METHODS[name]
        color = HexColor(hex_color)
        ranges = [(slot, _range([run["trajectory"][slot] for run in method["runs"]
                                 if run["trajectory"][slot] is not None]))
                  for slot in range(budget + 1)]
        observed = [(slot, bounds) for slot, bounds in ranges if bounds is not None]
        if len(observed) == 1:
            slot, bounds = observed[0]
            drawing.add(Line(x(slot), y(bounds["min"]), x(slot), y(bounds["max"]),
                             strokeColor=color, strokeWidth=1.2))
            for value in (bounds["min"], bounds["max"]):
                drawing.add(Line(x(slot) - 2.5, y(value), x(slot) + 2.5, y(value),
                                 strokeColor=color, strokeWidth=0.8))
            drawing.add(Circle(x(slot), y(bounds["mean"]), 2.8, fillColor=color, strokeColor=None))
            continue
        upper = _step([(slot, bounds["max"]) for slot, bounds in observed])
        lower = _step([(slot, bounds["min"]) for slot, bounds in observed])
        band = [coord for slot, value in [*upper, *reversed(lower)] for coord in (x(slot), y(value))]
        drawing.add(Polygon(band, strokeColor=None, fillColor=color, fillOpacity=BAND_OPACITY))
        step_mean = _step([(slot, bounds["mean"]) for slot, bounds in observed])
        plot(step_mean, strokeColor=color, strokeWidth=1.5,
             **({"strokeDashArray": list(dash)} if dash else {}))
    for name, value in data["thresholds"].items():
        drawing.add(Line(grid_left, y(value), x(budget), y(value), strokeColor=muted,
                         strokeWidth=0.8, strokeDashArray=list(THRESHOLDS[name][1])))


def _draw_figure(tasks, font):
    from reportlab.graphics.shapes import Circle, Drawing, Line, String
    from reportlab.lib.colors import HexColor

    panel_width = 318
    width, height = panel_width * len(tasks), 326
    drawing = Drawing(width, height)
    for index, (task, data) in enumerate(tasks.items()):
        _plot_panel(drawing, index * panel_width, 88, panel_width, task, data, font)
    entries = [(label, color, dash, name == "eohs") for name, (label, color, dash) in METHODS.items()
               if any(name in task["methods"] for task in tasks.values())]
    entries.extend((label, "#586779", dash, False) for label, dash in THRESHOLDS.values())
    for index, (label, hex_color, dash, endpoint) in enumerate(entries):
        x = (width - 278) / 2 + (index % 3) * 100
        y = 40 - (index // 3) * 14
        color = HexColor(hex_color)
        if endpoint:
            drawing.add(Circle(x + 8, y + 2, 2.4, fillColor=color, strokeColor=None))
        else:
            drawing.add(Line(x, y + 2, x + 16, y + 2, strokeColor=color, strokeWidth=1.3,
                             **({"strokeDashArray": list(dash)} if dash else {})))
        drawing.add(String(x + 19, y, label, fontName=font, fontSize=7.5,
                           fillColor=HexColor("#243447")))
    caption = "曲线为三次独立运行的均值，阴影为取值范围"
    if any("eohs" in task["methods"] for task in tasks.values()):
        caption += "，圆点与竖线为组合方法的终点均值与取值范围"
    caption_size = 6.8 if len(tasks) == 1 else 7.5
    drawing.add(String(width / 2, 10, caption, fontName=font, fontSize=caption_size, textAnchor="middle",
                       fillColor=HexColor("#586779")))
    return drawing


def write_figures(summary, out_dir, font_path=None):
    """Write the three-panel figure and each task panel as vector files."""
    from reportlab.graphics import renderPDF, renderSVG
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    face = TTFont("UnifiedSampleCJK", str(_plot_font(font_path)))
    pdfmetrics.registerFont(face)
    family = face.face.familyName.decode("utf-8")
    fallback = dict.fromkeys((family, "Noto Sans CJK SC", "Microsoft YaHei"))
    svg_family = ", ".join([*(f"'{name}'" for name in fallback), "sans-serif"])
    figures = {"sample_efficiency": summary["tasks"]}
    figures.update((f"sample_efficiency_{task}", {task: data})
                   for task, data in summary["tasks"].items())
    for basename, tasks in figures.items():
        drawing = _draw_figure(tasks, face.fontName)
        renderPDF.drawToFile(drawing, str(out_dir / f"{basename}.pdf"))
        svg = renderSVG.drawToString(drawing).replace(face.fontName, svg_family)
        # ReportLab's SVG renderer drops Polygon.fillOpacity; the only
        # polygons here are the min-to-max bands.
        svg = svg.replace("<polygon ", f'<polygon fill-opacity="{BAND_OPACITY}" ')
        (out_dir / f"{basename}.svg").write_text(svg, encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=ROOT / EXPERIMENT / "wave3a")
    parser.add_argument("--font", type=Path, help="TrueType font with Simplified Chinese glyphs")
    args = parser.parse_args(argv)
    if args.font is not None:
        try:
            args.font = validate_public_input_path(args.font, repo=ROOT)
        except ValueError as exc:
            parser.error(str(exc))
    args.out_dir = guard_output_path(args.out_dir, parser)
    guard_output_path(args.out_dir / "sample_efficiency_summary.json", parser)
    for basename in ("sample_efficiency", *(f"sample_efficiency_{task}" for task in TASKS)):
        for suffix in (".pdf", ".svg"):
            guard_output_path(args.out_dir / (basename + suffix), parser)
    summary = build_summary()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    write_figures(summary, args.out_dir, args.font)
    path = args.out_dir / "sample_efficiency_summary.json"
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
