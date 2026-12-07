"""Preregistered CVRP experiment and its isolated artifacts."""

import hashlib
import json
import os
import tempfile
from pathlib import Path

from agent_skill_loop.file_lock import exclusive_file_lock

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
PROTOCOL_PATH = HERE / "protocol.json"
PROTOCOL_SHA256 = hashlib.sha256(PROTOCOL_PATH.read_bytes()).hexdigest()
PROTOCOL = json.loads(PROTOCOL_PATH.read_bytes())
ARMS = tuple(PROTOCOL["arms"])
SEEDS = tuple(PROTOCOL["seeds"])
TEMPLATES = tuple(PROTOCOL["templates"])
STATIC = PROTOCOL["fixed_template"]


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def canonical_bytes(value) -> bytes:
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def digest(value) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def read_json(path: Path):
    return json.loads(path.read_bytes())


def publish_once(path: Path, value) -> str:
    data = canonical_bytes(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_file_lock(path.with_suffix(path.suffix + ".lock"), busy="bilevel_artifact_busy"):
        if path.exists():
            if path.read_bytes() != data:
                raise ValueError(f"bilevel_artifact_conflict:{path.name}")
        else:
            fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(name, path)
            finally:
                Path(name).unlink(missing_ok=True)
    return hashlib.sha256(data).hexdigest()


def cell_id(arm: str, seed: int) -> str:
    if arm not in ARMS or seed not in SEEDS:
        raise ValueError("invalid_bilevel_cell")
    return f"{arm}_s{seed}"
