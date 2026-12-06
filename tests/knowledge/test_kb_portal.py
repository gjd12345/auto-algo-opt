"""Tests for the offline, jargon-free Knowledge Exhibition Portal builder and CLI."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from frontend.build_kb_portal import (
    CUSTODY_PATH_TOKENS,
    EXPOSURE_ALLOWLIST,
    GEOMETRY_KEYS,
    H003_EXAMPLE_INSTANCE_ID,
    H003_SOURCE_SUITE_ID,
    PORTAL_SRC_DIR,
    SEALED_SUITE_DENYLIST,
    build_kb_portal,
    scrub_internal_jargon,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
RELEASE_DIR = REPO_ROOT / "knowledge_store" / "releases" / "20261127-main-co-workbench-m6-final"

# Fail-closed size budget for the shareable payload (bytes on disk).
PORTAL_DATA_JS_MAX_BYTES = 1_300_000

JARGON_PATTERN = re.compile(
    r"(Milestone\s*[1-6]|里程碑[一二三四五六1-6]|Wave\s*[1-4]|Waves\s*1[–-]4|\bM[1-6](?:\.\d+)?\b|\bH-00[1-9][a-z]?\b|\bH-010\b|\bS[12]-?R\d+\b|\barm_b[23]_[a-z0-9_]+\b|\bY_[01]{2}\b|\bIsland605\b)",
    re.I,
)


def test_scrub_internal_jargon_rewrites_codes_cleanly() -> None:
    sample = "M6 Wave 4 B3 arm_b3_2_offline_l3_c2_gated and H-003 (S2-R5, Island605, Y_11)"
    cleaned = scrub_internal_jargon(sample)
    assert not JARGON_PATTERN.search(cleaned), f"Remaining jargon in: {cleaned}"


def test_build_kb_portal_zero_jargon_and_zero_cdn(tmp_path: Path) -> None:
    if not RELEASE_DIR.is_dir():
        pytest.skip(f"Release directory absent: {RELEASE_DIR}")

    out_dir = tmp_path / "portal"
    res = build_kb_portal(release_dir=RELEASE_DIR, output_dir=out_dir)
    assert res["ok"] is True
    assert res["entries_embedded"] == 365
    assert res["sources_embedded"] == 132

    html_text = (out_dir / "index.html").read_text(encoding="utf-8")
    assert not re.search(r"<(script|link)[^>]+https?://", html_text, re.I)

    js_raw = (out_dir / "portal_data.js").read_text(encoding="utf-8")
    prefix = "window.__KB_PORTAL_DATA__="
    assert js_raw.startswith(prefix)
    payload = json.loads(js_raw[len(prefix) : -2])

    assert len(payload["entries"]) == 365
    assert len(payload["sources"]) == 132

    for entry in payload["entries"]:
        assert not JARGON_PATTERN.search(entry["display_title"]), (
            f"Jargon in display_title of {entry['id']}: {entry['display_title']}"
        )
        assert not JARGON_PATTERN.search(entry["clean_summary"]), (
            f"Jargon in clean_summary of {entry['id']}: {entry['clean_summary']}"
        )
        assert not JARGON_PATTERN.search(entry["clean_body"]), (
            f"Jargon in clean_body of {entry['id']}"
        )

    for src in payload["sources"]:
        assert not JARGON_PATTERN.search(src["display_title"]), (
            f"Jargon in source display_title of {src['id']}: {src['display_title']}"
        )

    for fname in ("app.js", "microlabs.js", "graph_view.js", "renderers.js"):
        src_text = (PORTAL_SRC_DIR / fname).read_text(encoding="utf-8")
        # Strip JS comments before checking visible UI template strings
        no_comments = re.sub(r"/\*[\s\S]*?\*/|//[^\n]*", "", src_text)
        # Allow JSON property lookup IDs like evidence-m6-... or theory-m6-... (internal keys),
        # check strictly for forbidden UI text tokens
        stripped_keys = re.sub(r'"(evidence|theory|method|framework)-[a-z0-9-]+"', '""', no_comments)
        assert not JARGON_PATTERN.search(stripped_keys), f"Jargon found in UI source {fname}"


def test_cli_build_portal_help_and_execution(tmp_path: Path) -> None:
    if not RELEASE_DIR.is_dir():
        pytest.skip(f"Release directory absent: {RELEASE_DIR}")
    out_dir = tmp_path / "cli_portal"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "knowledge_tools",
            "build-portal",
            "--release",
            str(RELEASE_DIR),
            "--output-dir",
            str(out_dir),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["ok"] is True
    assert (out_dir / "index.html").is_file()
    assert (out_dir / "portal_data.js").is_file()


def _build_payload(tmp_path: Path) -> tuple[dict, Path]:
    out_dir = tmp_path / "portal_policy"
    res = build_kb_portal(release_dir=RELEASE_DIR, output_dir=out_dir)
    assert res["ok"] is True
    js_raw = (out_dir / "portal_data.js").read_text(encoding="utf-8")
    prefix = "window.__KB_PORTAL_DATA__="
    assert js_raw.startswith(prefix)
    return json.loads(js_raw[len(prefix) : -2]), out_dir


def test_portal_payload_exposure_policy_is_fail_closed(tmp_path: Path) -> None:
    """Geometry may only appear under allowlisted suites; sealed ids and custody paths never appear."""
    if not RELEASE_DIR.is_dir():
        pytest.skip(f"Release directory absent: {RELEASE_DIR}")

    payload, _ = _build_payload(tmp_path)
    text = json.dumps(payload, ensure_ascii=False)

    for sid in SEALED_SUITE_DENYLIST:
        assert sid not in text, f"sealed suite id leaked into portal payload: {sid}"
    for token in CUSTODY_PATH_TOKENS:
        assert token not in text, f"custody-store path token leaked into portal payload: {token}"

    def walk(node, suite_id=None, exposure=None, path="$"):
        if isinstance(node, dict):
            sid = node.get("source_suite_id") or node.get("suite_id") or suite_id
            exp = node.get("exposure_status") or exposure
            for key, value in node.items():
                if key in GEOMETRY_KEYS:
                    assert sid is not None and exp in EXPOSURE_ALLOWLIST, (
                        f"geometry key {key!r} at {path}.{key} outside allowlisted suite "
                        f"(suite={sid!r}, exposure={exp!r})"
                    )
                walk(value, sid, exp, f"{path}.{key}")
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                walk(item, suite_id, exposure, f"{path}[{idx}]")

    walk(payload)

    h003 = payload["h003_preview"]
    assert h003["source_suite_id"] == H003_SOURCE_SUITE_ID
    assert h003["exposure_status"] in EXPOSURE_ALLOWLIST
    assert len(h003["instances"]) == 1
    assert set(h003["instances"][0]) == {"id", "size", "coords", "demands", "capacity"}
    for forbidden in ("routes", "lengths", "archived_length", "depot_only", "archived_theory", "by_size", "checks"):
        assert forbidden not in h003
        assert forbidden not in h003["instances"][0]


def test_h003_preview_matches_release_suite_and_legacy_dataset(tmp_path: Path) -> None:
    """Portal preview must equal the release suite instance and the legacy h003 dataset (zero drift)."""
    if not RELEASE_DIR.is_dir():
        pytest.skip(f"Release directory absent: {RELEASE_DIR}")

    payload, _ = _build_payload(tmp_path)
    inst = payload["h003_preview"]["instances"][0]

    suite = json.loads((RELEASE_DIR / "suites" / f"{H003_SOURCE_SUITE_ID}.json").read_text(encoding="utf-8"))
    src = next(i for i in suite["instances"] if i["instance_id"] == H003_EXAMPLE_INSTANCE_ID)
    assert inst["coords"] == [list(src["depot"])] + [list(c) for c in src["customer_coordinates"]]
    assert inst["demands"] == [0] + [int(q) for q in src["demands"]]
    assert inst["size"] == src["size"]
    assert inst["capacity"] == src["capacity"]

    legacy_path = REPO_ROOT / "frontend" / "h003_preview" / "data.js"
    if legacy_path.is_file():
        raw = legacy_path.read_text(encoding="utf-8")
        legacy = json.loads(raw[raw.index("=") + 1 : raw.rindex(";")])
        old = next(i for i in legacy["instances"] if i["id"] == H003_EXAMPLE_INSTANCE_ID)
        assert inst["coords"] == old["coords"]
        assert inst["demands"] == old["demands"]
        assert inst["capacity"] == old["capacity"]
        assert inst["size"] == old["size"]


def test_portal_payload_size_budget(tmp_path: Path) -> None:
    """Guard against payload regressions (the h003 experiment bundle must not be re-embedded)."""
    if not RELEASE_DIR.is_dir():
        pytest.skip(f"Release directory absent: {RELEASE_DIR}")

    _, out_dir = _build_payload(tmp_path)
    size = (out_dir / "portal_data.js").stat().st_size
    assert size <= PORTAL_DATA_JS_MAX_BYTES, f"portal_data.js is {size} bytes (budget {PORTAL_DATA_JS_MAX_BYTES})"
