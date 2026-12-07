"""Hold-out provisioning and custody-only reads for the frozen roster."""

from __future__ import annotations

import csv
import os
import subprocess
import tempfile
from pathlib import Path

from agent_skill_loop.file_lock import exclusive_file_lock
from agent_skill_loop.interface_design.blind_commitment import (
    _seal_cvrp_blind_120_suite,
    _sha256_payload,
    read_public_blind_commitment,
    require_external_custody_path,
)
from agent_skill_loop.interface_design.session_baseline import load_dev_or_public_suite

from . import PROTOCOL, PROTOCOL_SHA256, REPO, digest, publish_once, read_json, sha256_file

DEV = PROTOCOL["suites"]["development"]["id"]
BLIND = PROTOCOL["suites"]["blind"]["id"]
PUBLIC = PROTOCOL["suites"]["public"]
PRIVATE_NAME = "bilevel_gain_20261207_sealed.json"
COMMITMENT_NAME = "blind_commitment.json"


def principal() -> str:
    if os.name != "nt":
        return f"uid:{os.geteuid()}"
    executable = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "whoami.exe"
    output = subprocess.check_output([str(executable), "/user", "/fo", "csv", "/nh"])
    sid = next(csv.reader(output.decode("ascii", errors="replace").splitlines()))[-1]
    if not sid.startswith("S-1-"):
        raise RuntimeError("could_not_identify_custody_principal")
    return sid


def _live_directory(path: Path) -> Path:
    if any(part.lower().startswith(".agent_skill_custody") or part.lower() in {".trackb_custody", ".secrets"}
           for part in path.absolute().parts):
        raise ValueError("existing_custody_area_is_excluded")
    directory = require_external_custody_path(path, repo_root=REPO)
    if any(part.lower().startswith(".agent_skill_custody") or part.lower() in {".trackb_custody", ".secrets"}
           for part in directory.parts):
        raise ValueError("existing_custody_area_is_excluded")
    if not directory.is_dir():
        raise ValueError("provision_external_custody_directory_first")
    return directory


def _validate_suite(suite: dict, expected_id: str, count: int) -> dict:
    ids = [row["instance_id"] for row in suite["instances"]]
    if suite["suite_id"] != expected_id or len(ids) != count or len(set(ids)) != count:
        raise ValueError("unexpected_suite_identity_or_count")
    return suite


def load_search_suite(suite_id: str = DEV) -> dict:
    if suite_id != DEV:
        raise PermissionError("only_registered_dev_24_is_available_to_search")
    suite = load_dev_or_public_suite(DEV, split="dev_train", role="diagnostic_interactive")
    if suite.get("split") != "dev_train" or suite.get("suite_role") in {"final_blind_acceptance", "selection"}:
        raise PermissionError("unexpected_search_suite_role")
    return _validate_suite(suite, DEV, PROTOCOL["suites"]["development"]["count"])


def load_public_suites() -> list[dict]:
    return [
        _validate_suite(load_dev_or_public_suite(suite_id, split="heldout", role="external_evaluation"), suite_id, count)
        for suite_id, count in PUBLIC.items()
    ]


def _geometry_key(row: dict) -> str:
    return digest([list(map(float, row["depot"])),
                   sorted([float(x), float(y), float(q)]
                          for (x, y), q in zip(row["customer_coordinates"], row["demands"], strict=True)),
                   float(row["capacity"])])


def reject_overlap(blind: list[dict], other: list[dict]) -> None:
    keys = [_geometry_key(row) for row in blind]
    if len(set(keys)) != len(keys) or set(keys).intersection(_geometry_key(row) for row in other):
        raise ValueError("blind_instance_content_overlap")


def mock_suite(suite_id: str, *, blind: bool = False) -> dict:
    # These small fixtures exercise both fleet views without touching live hold-outs.
    instances = [
        {"instance_id": f"{suite_id}-{index}", "cell": f"fixture-{index % 2}", "size": 4,
         "depot": [0.0, 0.0], "customer_coordinates": [[1.0, 0.0], [1.0, 1.0 + index / 10],
                                                        [0.0, 1.0], [2.0 + index / 10, 0.0]],
         "demands": [1, 1, 1, 1], "capacity": 2, "k_vehicles": 2, "reference_objective": 9.0,
         "reference_kind": "solver_reference"}
        for index in range(4)
    ]
    return {"suite_id": suite_id, "instances": instances, "distance_convention": "euc_2d_float",
            "vehicle_limit_policy": "unconstrained", "suite_role": "final_blind_acceptance" if blind else "external"}


def seal_blind(
    root: Path, *, mode: str, custody_dir: Path | None, single_principal_host: bool = False,
) -> str:
    commitment_path = root / COMMITMENT_NAME
    if mode == "mock":
        if custody_dir is not None:
            raise ValueError("mock_does_not_use_real_custody")
        suite = mock_suite(BLIND, blind=True)
        return publish_once(commitment_path, {
            "schema_version": "bilevel-blind-mock/v1", "protocol_sha256": PROTOCOL_SHA256,
            "suite_id": BLIND, "instance_count": len(suite["instances"]),
            "suite_content_sha256": _sha256_payload(suite["instances"]),
        })
    if custody_dir is None:
        raise ValueError("live_custody_directory_required")
    private_path = _live_directory(custody_dir) / PRIVATE_NAME
    with exclusive_file_lock(private_path.with_suffix(".lock"), busy="bilevel_custody_busy"):
        if private_path.exists() or commitment_path.exists():
            raise FileExistsError("bilevel_commitment_or_private_artifact_already_exists")
        with tempfile.TemporaryDirectory(dir=private_path.parent, prefix=".bilevel-seal-") as staging:
            private_stage, public_stage = Path(staging) / PRIVATE_NAME, Path(staging) / COMMITMENT_NAME
            _seal_cvrp_blind_120_suite(
                suite_id=BLIND, exposure_status="locked_bilevel_gain_blind", schema_prefix="bilevel-gain",
                id_prefix="bilevel-blind", source_tag="independent_bilevel_blind", generator_version="bilevel-gain/v1",
                commitment_path=public_stage, sealed_path=private_stage, require_external_custody=True,
            )
            sealed = read_json(private_stage)
            excluded = load_dev_or_public_suite(
                PROTOCOL["suites"]["selection_excluded"], split="selection", role="selection")
            other = [row for suite in [load_search_suite(), excluded, *load_public_suites()]
                     for row in suite["instances"]]
            reject_overlap(sealed["instances"], other)
            commitment = read_json(public_stage)
            commitment.update(
                protocol_sha256=PROTOCOL_SHA256, custody_principal=principal(), disjointness_verified=True,
                custody_isolation_mode="single_principal_external_path" if single_principal_host else "distinct_principal",
            )
            os.replace(private_stage, private_path)
            return publish_once(commitment_path, commitment)


def read_commitment(root: Path, mode: str, *, for_search: bool = False) -> tuple[dict, str]:
    path = root / COMMITMENT_NAME
    if mode == "mock":
        if not path.exists():
            seal_blind(root, mode="mock", custody_dir=None)
        commitment = read_json(path)
        if commitment.get("schema_version") != "bilevel-blind-mock/v1" or commitment.get("instance_count") != 4:
            raise ValueError("unexpected_mock_commitment")
    else:
        commitment = read_public_blind_commitment(path, expected_suite_id=BLIND)
        if commitment.get("schema_version") != "bilevel-gain-commitment/v1" or (
                commitment.get("instance_count") != 120 or commitment.get("disjointness_verified") is not True):
            raise ValueError("unexpected_live_commitment")
        isolation = commitment.get("custody_isolation_mode")
        if isolation not in {"distinct_principal", "single_principal_external_path"}:
            raise ValueError("unexpected_custody_isolation_mode")
        if for_search and isolation == "distinct_principal" and commitment.get("custody_principal") == principal():
            raise PermissionError("search_and_blind_custody_must_use_distinct_principals")
    if commitment.get("suite_id") != BLIND or commitment.get("protocol_sha256") != PROTOCOL_SHA256:
        raise ValueError("unexpected_commitment_protocol")
    return commitment, sha256_file(path)


def open_blind(root: Path, *, mode: str, roster: dict, custody_dir: Path | None) -> dict:
    commitment, commitment_sha = read_commitment(root, mode)
    if roster.get("blind_commitment_sha256") != commitment_sha:
        raise ValueError("roster_commitment_mismatch")
    if mode == "mock":
        if custody_dir is not None:
            raise ValueError("mock_does_not_use_real_custody")
        sealed = mock_suite(BLIND, blind=True)
    else:
        if custody_dir is None or commitment.get("custody_principal") != principal():
            raise PermissionError("blind_evaluation_requires_the_original_custody_principal")
        sealed = read_json(_live_directory(custody_dir) / PRIVATE_NAME)
        for key in ("suite_id", "generator_source_sha256", "distance_convention", "vehicle_limit_policy", "instance_count"):
            if sealed.get(key) != commitment.get(key):
                raise ValueError(f"blind_binding_mismatch:{key}")
        for row, public in zip(sealed["instances"], commitment["instances"], strict=True):
            if row["instance_id"] != public["instance_id"] or _sha256_payload(row) != public["instance_sha256"]:
                raise ValueError("blind_instance_binding_mismatch")
    if _sha256_payload(sealed["instances"]) != commitment["suite_content_sha256"]:
        raise ValueError("blind_content_digest_mismatch")
    return {key: sealed[key] for key in ("suite_id", "instances", "distance_convention", "vehicle_limit_policy")}
