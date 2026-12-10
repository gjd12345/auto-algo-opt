"""Frozen Wave 1 helpers for the opt-in online bin packing dedup switches."""

from __future__ import annotations

import ast
from dataclasses import dataclass
import hashlib
import platform

from .budget_ledger import STAGE2


SKELETON_SPEC_VERSION = "v2"
TEMPERATURE_SCHEDULE_VERSION = "v1"
PARENT_SELECTION_VERSION = "v2"
RECENT_SKELETONS = 8
MAX_PARENTS = 4
TEMPERATURE_WINDOW = 8
FIXED_TEMPERATURE = 0.70


@dataclass(frozen=True)
class ObpDedupSwitches:
    skeleton_prompt: bool = False
    diversity_parents: bool = False
    adaptive_temperature: bool = False
    dedup_all: bool = False

    @classmethod
    def for_task(
        cls, task, *, skeleton_prompt=False, diversity_parents=False,
        adaptive_temperature=False, dedup_all=False,
    ):
        switches = cls(
            skeleton_prompt=skeleton_prompt or dedup_all,
            diversity_parents=diversity_parents or dedup_all,
            adaptive_temperature=adaptive_temperature or dedup_all,
            dedup_all=dedup_all,
        )
        if switches.enabled and task not in {"online_bin_packing", "obp"}:
            raise ValueError("OBP dedup switches require the online bin packing task")
        return switches

    @property
    def enabled(self):
        return self.skeleton_prompt or self.diversity_parents or self.adaptive_temperature

    @property
    def arm_tag(self):
        if self.dedup_all:
            return "all"
        return "_".join(name for name, enabled in (
            ("skeleton", self.skeleton_prompt), ("diversity", self.diversity_parents),
            ("temperature", self.adaptive_temperature),
        ) if enabled)

    def validate_budget(self, *, stage, total_cap, outer_cap, inner_cap=None,
                        mock=False, allow_nonstandard_budget=False):
        if allow_nonstandard_budget and not mock:
            raise ValueError("--allow-nonstandard-dedup-budget requires --mock")
        if (self.enabled and not allow_nonstandard_budget
                and ((stage, total_cap, outer_cap) != (STAGE2, 60, 3)
                     or (inner_cap is not None and inner_cap < 60))):
            raise ValueError(
                "OBP dedup requires --budget-mode stage2_equal_total --total-budget 60 --outer-budget-cap 3"
                " and --inner-cap of at least 60 when specified"
            )

    def metadata(self):
        if not self.enabled:
            return {}
        return {
            "obp_skeleton_prompt": self.skeleton_prompt,
            "obp_diversity_parents": self.diversity_parents,
            "obp_adaptive_temperature": self.adaptive_temperature,
            "obp_dedup_all": self.dedup_all,
            "skeleton_spec_version": SKELETON_SPEC_VERSION,
            "skeleton_python_version": platform.python_version(),
            "temperature_schedule_version": TEMPERATURE_SCHEDULE_VERSION,
            "parent_selection_version": PARENT_SELECTION_VERSION,
        }


class _Skeleton(ast.NodeTransformer):
    def __init__(self, function):
        self.names = {}
        self.parameters = {arg.arg for arg in function.args.args}

    def visit_Assign(self, node):
        node.value = self.visit(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id not in self.parameters:
                self.names.setdefault(target.id, f"v{len(self.names)}")
        node.targets = [self.visit(target) for target in node.targets]
        return node

    def visit_Name(self, node):
        node.id = self.names.get(node.id, node.id)
        return node

    def visit_Constant(self, node):
        if type(node.value) in (int, float):
            node.value = 0
        return node


def skeleton(source):
    """Hash the AST of a canonical, statically validated OBP score program."""
    tree = ast.parse(source)
    for function in tree.body:
        if isinstance(function, ast.FunctionDef):
            transform = _Skeleton(function)
            function.body = [transform.visit(statement) for statement in function.body]
    digest = hashlib.sha256(ast.dump(tree, include_attributes=False).encode("utf-8")).hexdigest()
    return digest, ast.unparse(tree)


def select_parents(rows, *, first_charged_b):
    """Prefer distinct structures in rank order, then backfill in that order."""
    def program_digest(row):
        return row.get("program_sha256") or hashlib.sha256(row["program"].encode("utf-8")).hexdigest()

    def rank(row):
        metrics = row["dev_metrics"]
        return (
            metrics["score"], metrics.get("max_over_bf_deficit", 0),
            metrics.get("shift_safety_regression", 0), first_charged_b(row),
            program_digest(row),
        )

    ordered = sorted(rows, key=rank)
    selected = []
    programs = set()
    structures = set()
    backfill = []
    for row in ordered:
        digest = program_digest(row)
        if digest in programs:
            continue
        programs.add(digest)
        structure, _ = skeleton(row["program"])
        if structure in structures:
            backfill.append(row)
            continue
        structures.add(structure)
        selected.append(row)
        if len(selected) == MAX_PARENTS:
            return selected
    return selected + backfill[:MAX_PARENTS - len(selected)]


def adaptive_temperature(duplicate_flags):
    """Map the last eight settled inner outcomes to a regular-call temperature."""
    window = duplicate_flags[-TEMPERATURE_WINDOW:]
    if len(window) < TEMPERATURE_WINDOW:
        return FIXED_TEMPERATURE
    duplicate_count = sum(window)
    if duplicate_count < 2:
        return 0.55
    if duplicate_count < 4:
        return FIXED_TEMPERATURE
    return 0.90
