import hashlib
import json
import os
import re
from pathlib import Path

import pytest

from knowledge_tools.core import (
    build_release,
    read_json,
    resolve_release,
    sha256_file,
    validate_release,
    validate_workspace,
    write_json,
)
from research_agent.tools.kb_tools import KnowledgeBaseTool, verify_pinned_release
from tools import build_bilevel_kb_release as builder


BASELINE_ID = "20261127-main-co-workbench-m6-final"
RELEASE_ID = "20261209-bilevel-prior-kb-v3"
SOURCE_ID = "src-bilevel-prior-cards-20261209"
BASELINE_MANIFEST = "1c634dffd7200f29f867d7dbb73469231182915afecb9ef2230275eb79e30535"
STORE = Path(__file__).resolve().parents[1] / "knowledge_store"
BASELINE = STORE / "releases" / BASELINE_ID
VARIANTS = {"cvrp": "standard_cvrp", "tsp": "standard_tsp", "obp": "online_bp"}
ROLE_SCHEMA = {
    "atomic_operator": ("method", "local_implementation"),
    "math_structure": ("evidence", "math_observation"),
    "boundary_physics": ("evidence", "failure_antipattern"),
}
OPERATOR_OPTIONS = {
    "cvrp": {
        "destroy": ("string_sisr", "radial_random", "none"),
        "recreate": ("regret_blink", "greedy_best_insert"),
        "local_search": ("full_cross_route", "intra_2opt_only"),
        "infeasible_excursion": ("adaptive_penalty", "strict_feasible"),
    },
    "tsp": {
        "candidate_graph": ("alpha_1tree", "geometric_knn"),
        "local_search": ("two_three_or_opt", "two_or_opt", "two_opt_only"),
        "perturbation": ("gls_double_bridge", "gls_only"),
    },
    "obp": {
        "action_space": ("anyfit", "open_aware"),
        "guard_mode": ("none", "tight_guard", "relaxed_guard"),
        "feature_profile": ("full_complementary", "residual_only"),
    },
}
MATH_CARDS = {
    "cvrp-radial-shell-excess",
    "cvrp-feasibility-penalty-interval",
    "tsp-one-tree-alpha",
    "tsp-gls-features",
    "obp-prefix-dyadic-invariance",
    "obp-complementary-potential",
}
BOUNDARY_SYMPTOMS = {
    "cvrp-heavy-demand-domain": ["nonfinite_score", "compile_or_runtime_error"],
    "cvrp-tight-capacity-lockin": ["stagnation", "tight_capacity_lockin"],
    "tsp-neighborhood-cycle": ["stagnation", "cycle_trap"],
    "tsp-low-alpha-overpenalty": ["stagnation", "high_dual_gap"],
    "obp-exact-fit": ["stagnation", "below_best_fit", "exact_fit_missed"],
    "obp-eager-opening-drift": ["distribution_shift_regression", "over_opening"],
    "obp-absolute-threshold": ["scale_invariance_violation"],
}
REQUIRED_SECTIONS = (
    "定义或方法步骤",
    "适用条件、假设与限制",
    "来源及支持的具体结论",
    "代码和评测关联",
    "未确认项与冲突证据",
)
FROZEN_NAME = re.compile(
    r"(?<![a-z0-9])(?:cvrplib|set[\s_-]+x|a\s*/\s*b\s*/\s*p|blind[\s_-]+120|"
    r"tsplib|weibull|bpplib|eoh[-\s_]s[\s_-]+256|hard[\s_-]+large)(?![a-z0-9])",
    re.IGNORECASE,
)
SELECTION_DIRECTIVE = re.compile(
    r"\b(?:must|always)\s+(?:select|choose|use|pick)\b|(?:必须|务必|一律)(?:选择|使用|采用)",
    re.IGNORECASE,
)


def _pointer_state(store):
    state = {}
    for name in ("current", "current.path"):
        path = store / name
        if os.path.lexists(path):
            state[name] = (
                os.readlink(path) if path.is_symlink() else path.read_bytes(),
                path.lstat().st_mtime_ns,
            )
    return state


def _listed_files(release):
    return {item["path"]: item["sha256"] for item in read_json(release / "manifest.json")["files"]}


def _new_cards(release):
    entries = release / "entries"
    baseline_filenames = {path.name for path in (BASELINE / "entries").glob("*.json")}
    return {
        path.stem: read_json(path)
        for path in entries.glob("*.json")
        if path.name not in baseline_filenames
    }


@pytest.fixture(scope="module")
def built_release(tmp_path_factory):
    root = tmp_path_factory.mktemp("bilevel-release")
    store = root / "knowledge_store"
    store.mkdir()
    (store / "current").write_bytes(b"releases/existing-release")
    pointer_before = _pointer_state(store)
    repo_pointer_before = _pointer_state(STORE)
    output = root / "build.json"

    assert builder.main([
        "--baseline-release", str(BASELINE),
        "--store-dir", str(store),
        "--release-id", RELEASE_ID,
        "--output-json", str(output),
    ]) == 0

    result = read_json(output)
    release = store / "releases" / RELEASE_ID
    assert Path(result["release"]) == release
    assert result["release_id"] == RELEASE_ID
    assert result["pointer"] is None
    assert _pointer_state(store) == pointer_before
    assert _pointer_state(STORE) == repo_pointer_before
    return release, result


def test_release_preserves_baseline_and_public_assets(built_release):
    release, result = built_release
    baseline_status = validate_release(BASELINE)
    assert baseline_status["errors"] == []
    assert baseline_status["manifest_sha256"] == BASELINE_MANIFEST
    release_status = validate_release(release)
    assert release_status["errors"] == []
    assert release_status["manifest_sha256"] == result["manifest_sha256"]

    allowed_splits = {"dev", "dev_train"}
    baseline_index = read_json(BASELINE / "suites" / "index.json")
    suites = read_json(release / "suites" / "index.json")["suites"]
    assert suites == [row for row in baseline_index["suites"] if row["split"] in allowed_splits]
    suite_ids = {row["suite_id"] for row in suites}
    protected_role = re.compile(r"(?:^|[_ -])(?:heldout|select(?:ion)?|final|blind)(?:$|[_ -])", re.I)
    assert suites
    assert all(not protected_role.search(f'{row["suite_id"]}_{row["suite_role"]}') for row in suites)
    for folder, pattern, prefix in (
        ("suites", "*.json", ""), ("routes", "*.json", ""), ("traces", "*.json", ""),
        ("workbench_data", "suite_*.js", "suite_"),
    ):
        baseline_files = {path.name for path in (BASELINE / folder).glob(pattern)}
        expected_files = {name for name in baseline_files if Path(name).stem.removeprefix(prefix) in suite_ids}
        if folder == "suites":
            expected_files.add("index.json")
        assert {path.name for path in (release / folder).glob(pattern)} == expected_files
    for row in suites:
        payload = read_json(release / row["path"])
        assert payload["suite_id"] == row["suite_id"] and payload["split"] in allowed_splits
    core_script = (release / "workbench_data" / "core.js").read_text(encoding="utf-8").strip()
    core = json.loads(core_script.removeprefix("window.__WB_CORE__=").removesuffix(";"))
    assert core["suites"] == suites and "h003_preview" not in core
    assert core["summary"]["suites"].keys() == suite_ids
    assert all(
        row["suite_id"] in suite_ids and row.get("train_suite_id", row["suite_id"]) in suite_ids
        for row in core["selection"]["analyses"].values()
    )
    for block in ("scale_stress", "published_results"):
        assert all(row["suite_id"] in suite_ids for row in core[block]["records"])
    workbench = read_json(release / "workbench_manifest.json")
    assert workbench["suite_count"] == len(suites)
    regenerated = {
        "sources.json", "index.json", "relations.json", "version_diff.json",
        "suites/index.json", "workbench_manifest.json", "workbench_data/core.js",
    }
    published = _listed_files(release)
    inherited = _listed_files(BASELINE)
    assert {"dashboard.html", "inventory.json", "taxonomy.json", "workbench_manifest.json"} <= inherited.keys()
    assert any(path.startswith("workbench_data/") for path in inherited)
    for relative, digest in inherited.items():
        if relative in regenerated:
            continue
        if relative.startswith(("suites/", "routes/", "traces/", "workbench_data/suite_")):
            suite_id = Path(relative).stem
            if relative.startswith("workbench_data/"):
                suite_id = suite_id.removeprefix("suite_")
            if suite_id not in suite_ids:
                assert relative not in published
                continue
        assert published.get(relative) == digest, relative

    old_rows = read_json(BASELINE / "relations.json")["rows"]
    new_rows = {row["entry_id"]: row for row in read_json(release / "relations.json")["rows"]}
    assert len(new_rows) == len(old_rows) + 36
    assert all(new_rows[row["entry_id"]] == row for row in old_rows)

    old_sources = read_json(BASELINE / "sources.json")["sources"]
    new_sources = read_json(release / "sources.json")["sources"]
    assert len(new_sources) == len(old_sources) + 1 == result["source_count"]
    [source] = [source for source in new_sources if source["id"] == SOURCE_ID]
    assert [item for item in new_sources if item["id"] != SOURCE_ID] == old_sources
    assert source["url"] == "https://github.com/gjd12345/auto-algo-opt"
    assert source["year"] == 2026
    assert source["read_depth"] == "full_text_local"
    assert source["selected"] is True
    assert source["title"] and source["authors"] and source["selection_reason"]


def test_all_card_slots_roles_and_metadata(built_release):
    release, result = built_release
    workspace = validate_workspace(release)
    assert workspace["errors"] == []
    assert workspace["entry_count"] == result["entry_count"] == 365 + 36
    cards = _new_cards(release)
    atomic = {
        f"bilevel-op-{family}-{slot.replace('_', '-')}-{option.replace('_', '-')}":
            (family, "atomic_operator", slot, option)
        for family, slots in OPERATOR_OPTIONS.items()
        for slot, options in slots.items()
        for option in options
    }
    expected = {
        **atomic,
        **{
            f"bilevel-math-{name}": (name.split("-", 1)[0], "math_structure", None, None)
            for name in MATH_CARDS
        },
        **{
            f"bilevel-bound-{name}": (name.split("-", 1)[0], "boundary_physics", None, None)
            for name in BOUNDARY_SYMPTOMS
        },
    }
    assert len(expected) == 36
    assert cards.keys() == expected.keys()
    for entry_id, (family_key, role, slot, option) in expected.items():
        card = cards[entry_id]
        assert card["id"] == entry_id
        attrs = card["attributes"]
        meta = attrs["bilevel_meta"]
        family = "online_bin_packing" if family_key == "obp" else family_key
        assert card["problem_family"] == meta["problem_family"] == family, entry_id
        assert (card["type"], attrs["knowledge_tier"]) == ROLE_SCHEMA[role], entry_id
        assert "entry_type" not in card
        assert attrs["problem_variant"] == VARIANTS[family_key], entry_id
        if family_key != "cvrp":
            assert attrs["variant_adaptation_note"].strip(), entry_id
        assert card["status"] == "reviewed"
        assert {family, f"bilevel_card:{role}"} <= set(card["tags"]), entry_id
        assert card["source_refs"] == [SOURCE_ID]
        assert card.get("code_refs", []) == []
        assert (meta["card_role"], meta["slot"], meta["option_value"]) == (role, slot, option)
        assert isinstance(meta["evolvable"], bool)
        if role != "atomic_operator":
            assert meta["evolvable"] is False
        elif family_key == "cvrp" and slot == "destroy":
            assert meta["evolvable"] is (option != "none")
        for field in ("compat_rules", "failure_symptoms"):
            assert isinstance(meta[field], list), entry_id
            assert all(isinstance(item, str) and item.strip() for item in meta[field]), entry_id
        assert meta["prompt_guidance"].strip(), entry_id
        if role == "boundary_physics":
            assert meta["failure_symptoms"] == BOUNDARY_SYMPTOMS[entry_id.removeprefix("bilevel-bound-")]


def test_card_payloads_are_lf_hashed_and_free_of_frozen_suite_guidance(built_release):
    release, _ = built_release
    for entry_id, card in _new_cards(release).items():
        entry = release / "entries" / entry_id
        metadata_bytes = entry.with_suffix(".json").read_bytes()
        body_bytes = entry.with_suffix(".md").read_bytes()
        assert hashlib.sha256(body_bytes).hexdigest() == card["content_sha256"], entry_id
        for payload in (metadata_bytes, body_bytes):
            assert b"\r" not in payload and payload.endswith(b"\n"), entry_id
            content = payload.decode("utf-8")
            assert not FROZEN_NAME.search(content), entry_id
            assert not SELECTION_DIRECTIVE.search(content), entry_id
        body = body_bytes.decode("utf-8")
        assert all(body.count(f"\n## {section}\n") == 1 for section in REQUIRED_SECTIONS), entry_id

    geometric = release / "entries" / "bilevel-op-tsp-candidate-graph-geometric-knn.md"
    body = geometric.read_text(encoding="utf-8")
    for name, value in (("alpha_norm", "0"), ("dual_gap_norm", "0"), ("alpha_rank", r"1\.0")):
        assert re.search(rf"{name}\s*=\s*{value}(?![\d.])", body), name

    regret_blink = release / "entries" / "bilevel-op-cvrp-recreate-regret-blink.md"
    regret_body = regret_blink.read_text(encoding="utf-8")
    assert "确定性" in regret_body and "不随机跳过" in regret_body


@pytest.mark.parametrize("leak", (
    "cVrPlIb", "SeT X", "a/B/p", "Blind 120", "TsPLIB", "wEiBuLl", "BPPLIB",
    "EoH-S 256", "Hard Large", "must select this config", "必须选择此配置",
    "config must be set to tight_guard", "必须采用 greedy_best_insert",
))
def test_leakage_guard_rejects_forbidden_content(leak):
    with pytest.raises(ValueError):
        builder.assert_zero_leakage(Path("card.json"), f'{{"prompt_guidance": "{leak}"}}')
    with pytest.raises(ValueError):
        builder.assert_zero_leakage(Path("card.md"), f"# Structural card\n\n{leak}\n")


def test_leakage_guard_allows_general_structural_guidance():
    builder.assert_zero_leakage(
        Path("card.md"), "Compare insertion options under capacity constraints. CVRPLIBRARY is one word.",
    )


def test_json_report_cannot_create_store_pointer(tmp_path):
    with pytest.raises(SystemExit) as error:
        builder.main(["--store-dir", str(tmp_path), "--output-json", str(tmp_path / "current.path")])
    assert error.value.code == 2
    assert _pointer_state(tmp_path) == {}


def test_cli_activates_only_by_explicit_flag(tmp_path):
    workspace = tmp_path / "workspace"
    store = tmp_path / "knowledge_store"
    write_json(workspace / "inventory.json", {"files": [], "tracked_file_count": 0})
    write_json(workspace / "sources.json", {"sources": []})
    write_json(workspace / "taxonomy.json", {"pages": []})
    entry_path = workspace / "entries" / "fixture-entry.md"
    entry_path.parent.mkdir()
    entry_path.write_text(
        "# Fixture entry\n" + "".join(f"\n## {section}\n\nFixture.\n" for section in REQUIRED_SECTIONS),
        encoding="utf-8", newline="\n",
    )
    write_json(entry_path.with_suffix(".json"), {
        "id": "fixture-entry",
        "title": "Fixture entry",
        "type": "evidence",
        "category": "evidence",
        "status": "reviewed",
        "source_refs": [],
        "evidence_refs": [],
        "content_sha256": sha256_file(entry_path),
    })
    bundle_paths = ("suites/index.json", "results/per_instance_records.json", "results/summary.json")
    for filename in bundle_paths:
        write_json(workspace / filename, {})
    write_json(workspace / "workbench_manifest.json", {
        "files": [{"path": filename, "sha256": sha256_file(workspace / filename)} for filename in bundle_paths],
    })
    dashboard = workspace / "dashboard"
    (dashboard / "workbench_data").mkdir(parents=True)
    (dashboard / "dashboard.html").write_bytes(b"<!doctype html>\n")
    (dashboard / "workbench_data" / "core.js").write_bytes(b"window.__WB_CORE__={};\n")
    baseline_id = "fixture-base"
    baseline = Path(build_release(
        workspace, store, baseline_id, workbench_bundle=workspace, dashboard_dir=dashboard, activate=False,
    )["release"])
    pointer = store / "current"
    pointer.write_bytes(f"releases/{baseline_id}".encode("ascii"))
    assert resolve_release(pointer) == baseline

    release_id = "fixture-prior-release"
    args = [
        "--baseline-release", str(baseline),
        "--store-dir", str(store),
        "--release-id", release_id,
    ]
    built_path = tmp_path / "built.json"
    assert builder.main([*args, "--output-json", str(built_path)]) == 0
    built = read_json(built_path)
    release = store / "releases" / release_id
    assert resolve_release(pointer) == baseline
    published = (release / "manifest.json").read_bytes()
    with pytest.raises(FileExistsError, match="immutable"):
        builder.build_bilevel_kb_release(baseline_release=baseline, store_dir=store, release_id=release_id)
    assert (release / "manifest.json").read_bytes() == published

    # Verify --activate-only rejects wrong digest and activates existing immutable release on match.
    wrong_digest = "0" * 64 if built["manifest_sha256"] != "0" * 64 else "1" * 64
    with pytest.raises(ValueError, match="kb_pinned_manifest_sha256_mismatch"):
        builder.main([
            "--store-dir", str(store), "--release-id", release_id,
            "--activate-only", "--expected-manifest-sha256", wrong_digest,
        ])
    assert resolve_release(pointer) == baseline
    assert builder.main([
        "--store-dir", str(store), "--release-id", release_id,
        "--activate-only", "--expected-manifest-sha256", built["manifest_sha256"],
    ]) == 0
    assert resolve_release(pointer) == release
    assert (release / "manifest.json").read_bytes() == published

    # Verify --activate directly updates current in a fresh store.
    store_2 = tmp_path / "knowledge_store_2"
    assert builder.main([
        "--baseline-release", str(baseline),
        "--store-dir", str(store_2),
        "--release-id", release_id,
        "--activate",
    ]) == 0
    assert resolve_release(store_2 / "current") == store_2 / "releases" / release_id


def test_pinning_and_search_by_family_role_and_symptom(built_release, tmp_path):
    release, result = built_release
    digest = result["manifest_sha256"]
    verified = verify_pinned_release(release, release_id=RELEASE_ID, manifest_sha256=digest)
    assert verified["ok"] and Path(verified["release"]) == release
    with pytest.raises(ValueError, match="kb_pinned_release_id_mismatch"):
        verify_pinned_release(release, release_id=BASELINE_ID, manifest_sha256=digest)
    wrong_digest = "0" * 64 if digest != "0" * 64 else "1" * 64
    with pytest.raises(ValueError, match="kb_pinned_manifest_sha256_mismatch"):
        KnowledgeBaseTool(tmp_path / "wrong-pin", kb_store_path=release,
                          pinned_release_id=RELEASE_ID, pinned_manifest_sha256=wrong_digest)

    kb = KnowledgeBaseTool(tmp_path / "lookup", kb_store_path=release,
                           pinned_release_id=RELEASE_ID, pinned_manifest_sha256=digest)
    assert kb.release_dir == release
    assert kb.release_id == RELEASE_ID and kb.manifest_sha256 == digest
    cards = _new_cards(release)
    searches = (
        ("atomic_operator", "cvrp", "bilevel-op-"),
        ("math_structure", "tsp", "bilevel-math-"),
        ("exact_fit_missed", "online_bin_packing", "bilevel-bound-obp-exact-fit"),
    )
    for query, family, prefix in searches:
        hits = kb.search(query=query, limit=10, problem_family=family)["results"]
        matching = [hit["id"] for hit in hits if hit["id"].startswith(prefix)]
        assert matching, (query, hits)
        for card_id in matching:
            meta = cards[card_id]["attributes"]["bilevel_meta"]
            assert meta["problem_family"] == family
            assert query == meta["card_role"] or query in meta["failure_symptoms"]
    entry = kb.read(entry_id="bilevel-bound-obp-exact-fit")["entry"]
    assert entry["attributes"] == cards[entry["id"]]["attributes"]
    assert "surv_after" in entry["body"]
    events = [json.loads(line) for line in kb.log_path.read_text(encoding="utf-8").splitlines()]
    assert {event["op"] for event in events} == {"kb_search", "kb_read"}
    assert all(event["release_id"] == RELEASE_ID and event["manifest_sha256"] == digest for event in events)
