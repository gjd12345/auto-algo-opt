"""Resolve experiment paths without crossing immutable or sealed roots."""

import os
from pathlib import Path
import stat


REPO = Path(__file__).resolve().parents[1]
PROTECTED_OUTPUT_ROOTS = (
    "eoh_frozen", "benchmarks/eohs_v1", "knowledge_store",
    "experiments/quality_upgrade", "experiments/bilevel_v3/stage2",
    "experiments/unified_i1_i2/wave1",
)


def _custody_roots(repo):
    return (repo / ".secrets", repo.parent.parent / ".agent_skill_custody",
            Path.home() / ".agent_skill_custody")


def _outside_roots(path, roots, message):
    lexical = Path(os.path.abspath(path))
    for root in roots:
        if lexical.is_relative_to(root):
            raise ValueError(f"{message}: {root}")
    resolved = lexical.resolve()
    for root in roots:
        if resolved.is_relative_to(root.resolve()):
            raise ValueError(f"{message}: {root}")
    return resolved


def validate_output_path(path, *, repo=None):
    repo = REPO if repo is None else repo
    roots = (*(repo / name for name in PROTECTED_OUTPUT_ROOTS), *_custody_roots(repo))
    resolved = _outside_roots(path, roots, "Output cannot be written to protected path")
    try:
        info = os.stat(resolved)
    except FileNotFoundError:
        return resolved
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        raise ValueError("Output cannot overwrite multiply hard-linked file")
    return resolved


def validate_public_input_path(path, *, repo=None):
    return _outside_roots(path, _custody_roots(REPO if repo is None else repo),
                          "Input must be exported to a public path")
