"""Track B outer diagnostics, guidance quotas, and conservative hook pruning."""

from __future__ import annotations

import ast
import hashlib
import json
import math
import operator
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from fractions import Fraction
from itertools import groupby
from typing import Any, Iterable, Mapping, Sequence

from agent_skill_loop.cvrp_workbench.protocol import ALLOWED_DISTANCE_CONVENTIONS


def _radial_inputs(
    radii: Iterable[float], demands: Iterable[float], capacity: float
) -> tuple[list[tuple[float, Fraction]], Fraction]:
    # Inputs are serialized decimal loads. Exact load arithmetic avoids adding a
    # whole layer when ordinary floating-point summation rounds past a multiple of Q.
    load_limit = Fraction(str(capacity))
    if load_limit <= 0:
        raise ValueError("capacity must be positive")
    pairs = [(float(radius), Fraction(str(load))) for radius, load in zip(radii, demands, strict=True)]
    if any(not math.isfinite(radius) or radius < 0 or load < 0 for radius, load in pairs):
        raise ValueError("radii and demands must be finite and nonnegative")
    return pairs, load_limit


def _classic_bound(pairs: Sequence[tuple[float, Fraction]], capacity: Fraction) -> float:
    return 2.0 * math.fsum(radius * float(load / capacity) for radius, load in pairs)


def _layer_bound(pairs: Sequence[tuple[float, Fraction]], capacity: Fraction) -> float:
    # For descending radius groups, all demand already seen is outside the
    # following interval. Equal radii must be added before counting that interval.
    layers = []
    tail_demand = Fraction()
    previous_radius = max((radius for radius, _ in pairs), default=0.0)
    for radius, group in groupby(sorted(pairs, key=operator.itemgetter(0), reverse=True), operator.itemgetter(0)):
        layers.append((previous_radius - radius) * math.ceil(tail_demand / capacity))
        tail_demand += sum((load for _, load in group), Fraction())
        previous_radius = radius
    layers.append(previous_radius * math.ceil(tail_demand / capacity))
    return 2.0 * math.fsum(layers)


def radial_lower_bound(radii: Iterable[float], demands: Iterable[float], capacity: float) -> float:
    """Compute the classical demand-weighted radial bound."""
    return _classic_bound(*_radial_inputs(radii, demands, capacity))


def layered_radial_bound(radii: Iterable[float], demands: Iterable[float], capacity: float) -> float:
    """Integrate the exact ceiling step function in O(n log n) time."""
    return _layer_bound(*_radial_inputs(radii, demands, capacity))


def _cvrp_radial_inputs(
    instance: Mapping[str, Any], distance_convention: str
) -> tuple[list[tuple[float, Fraction]], Fraction]:
    if distance_convention not in ALLOWED_DISTANCE_CONVENTIONS:
        raise ValueError(f"unsupported distance convention: {distance_convention}")
    x0, y0 = instance["depot"]
    radii = [math.hypot(x - x0, y - y0) for x, y in instance["customer_coordinates"]]
    if distance_convention == "euc_2d_nint":
        radii = [math.floor(radius + 0.5) for radius in radii]
    return _radial_inputs(radii, instance["demands"], instance["capacity"])


def cvrp_radial_bounds(
    instance: Mapping[str, Any], distance_convention: str = "euc_2d_float"
) -> tuple[float, float]:
    """Return (R, R_layer) using only depot distances.

    In a metric, every route crossing radius r contributes at least 2 dr to
    its length and carries at most Q of outside demand. The ceiling gives
    the minimum crossing count and dominates the fractional count in R.
    Nearest-integer distances retain algebraic dominance but can violate the
    triangle inequality, so their values are descriptive diagnostics.
    """
    pairs, capacity = _cvrp_radial_inputs(instance, distance_convention)
    return _classic_bound(pairs, capacity), _layer_bound(pairs, capacity)


def _coefficient_of_variation(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    mean = math.fsum(values) / len(values)
    return (math.fsum((value / mean - 1.0) ** 2 for value in values) / len(values)) ** 0.5 if mean else 0.0


def diagnose_bottlenecks(
    instances: Iterable[Mapping[str, Any]],
    objectives_by_id: Mapping[str, float | None],
    *,
    distance_convention: str = "euc_2d_float",
) -> dict[str, Any]:
    """Aggregate relative layer gaps by capacity, demand, and radial pressure.

    The caller supplies eligible objective observations from the dev evaluator.
    Output contains only aggregate counts and dimensionless means.
    """
    groups: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for instance in instances:
        objective = objectives_by_id.get(str(instance["instance_id"]))
        if objective is None or not math.isfinite(objective):
            continue
        pairs, capacity = _cvrp_radial_inputs(instance, distance_convention)
        layer = _layer_bound(pairs, capacity)
        if layer <= 0.0:
            continue
        fleet = math.ceil(sum((q for _, q in pairs), Fraction()) / capacity)
        pressure = "tight" if fleet * 5 >= len(pairs) else "moderate"
        loads = [float(load / capacity) for _, load in pairs]
        demand = "heterogeneous" if _coefficient_of_variation(loads) >= 0.45 else "uniform"
        radii = [radius for radius, _ in pairs]
        radial = "spread" if _coefficient_of_variation(radii) >= 0.45 else "compact"
        positive_radii = [radius for radius in radii if radius > 0.0]
        scale = math.fsum(positive_radii) / len(positive_radii)
        groups[f"{pressure}/{demand}/{radial}"].append(((objective - layer) / layer, layer / (2 * len(pairs) * scale)))
    slices = [
        {
            "cluster": cluster,
            "count": len(rows),
            "mean_gap_to_R_layer": math.fsum(gap for gap, _ in rows) / len(rows),
            "mean_layer_intensity": math.fsum(intensity for _, intensity in rows) / len(rows),
        }
        for cluster, rows in groups.items()
    ]
    slices.sort(key=lambda row: (-row["mean_gap_to_R_layer"], row["cluster"]))
    return {"observed_count": sum(row["count"] for row in slices), "slices": slices}


MAX_KB_SUMMARIES = 3
MAX_KB_SUMMARY_CHARS = 180
MAX_PRINCIPLE_RULES = 5
MAX_PRINCIPLE_RULE_CHARS = 130
MAX_PRIMITIVES = 6
MAX_PRIMITIVE_TABLE_CHARS = 480
MAX_CONTEXT_CHARS = 2200

# S is the mean positive depot radius. The dimensionless ratios commute with
# translations, rotations, reflections, coordinate scales, and common load scales.
DIMENSIONLESS_PRIMITIVES = (
    "Radial | depot radius / S | offset",
    "Edge | customer distance / S | proximity",
    "Savings | merge distance saved / S | merge priority",
    "Fill | route load / Q | packing pressure",
    "Slack | remaining capacity / Q | feasible headroom",
    "Layer intensity | R_layer / (2 n S) | instance context",
)
_SCALE_CONTRACT = (
    "S = mean positive depot radius. Zero for zero divisors. "
    "R_layer = 2 integral ceil(D(r)/Q) dr, with D(r) demand beyond r. "
    "Ratios are invariant under rigid motion and uniform scaling."
)
_TABLE_HEADER = "Primitive | Ratio | Use"
_PROSE_RULE = re.compile(r"[A-Z][A-Za-z' -]*(?:[,.;:][ A-Za-z' -]+)*[.!?]")
_CODE_FENCE = re.compile(r"^(`{3,}|~{3,})(.*)$")
_NON_PRINCIPLE = re.compile(
    r"\b(?:blind|sealed|heldout|coordinates?|custody|token|benchmark|CVRPLib)\b"
    r"|\b(?:def|class|return|import|lambda|raise|exec|eval|print|for|while|if|try|assert)\s"
    r"(?=[A-Za-z]+\s*(?:[=:({]|$))",
    re.IGNORECASE,
)


def strip_principle_rules(fragments: Iterable[str]) -> tuple[str, ...]:
    """Project offline distillation onto plain prose sentences without executable fragments."""
    rules: list[str] = []
    code_fence: str | None = None
    for fragment in fragments:
        for raw_line in fragment.splitlines():
            line = raw_line.strip()
            fence = _CODE_FENCE.fullmatch(line)
            if fence:
                marker, suffix = fence.groups()
                if code_fence is None:
                    code_fence = marker
                elif marker.startswith(code_fence) and not suffix.strip():
                    code_fence = None
                continue
            if code_fence is not None or _NON_PRINCIPLE.search(line):
                continue
            line = " ".join(re.sub(r"`+[^`]*`+", "", line.removeprefix("- ").removeprefix("* ")).split())
            if len(line) <= MAX_PRINCIPLE_RULE_CHARS and _PROSE_RULE.fullmatch(line) and line not in rules:
                rules.append(line)
                if len(rules) == MAX_PRINCIPLE_RULES:
                    return tuple(rules)
    return tuple(rules)


@dataclass(frozen=True)
class OfflinePrincipleMemory:
    source: str
    rules: tuple[str, ...]

    @property
    def sha256(self) -> str:
        payload = json.dumps({"source": self.source, "rules": self.rules}, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# Domain principles reviewed and distilled offline from source CVRP studies.
# The runtime loads only these frozen sentences, independently of the 365-card
# KB and target suites.
_OFFLINE_MEMORY = OfflinePrincipleMemory(
    source="experiments/milestone3_5/dev_seed/source_memory/cvrp_construct",
    rules=(
        "Normalize distance and load terms by instance depot scale and capacity "
        "so selection priorities stay invariant across unit scaling.",
        "Pair direct merge savings with radial asymmetry between endpoints to align peripheral routes and shorten empty return legs.",
        "Weight candidate moves by remaining capacity slack rather than raw distance alone to protect feasible headroom under tight loads.",
        "Combine multiplicative gating with smooth saturation ratios "
        "so extreme spatial or demand outliers never monopolize move selection.",
        "Favor low-overhead algebraic priority expressions over super-quadratic recomputation "
        "so tight wall deadlines preserve completion.",
    ),
)


def load_offline_principle_memory() -> OfflinePrincipleMemory:
    """Return the fixed source-only artifact shared by Star and Transfer."""
    return _OFFLINE_MEMORY


@dataclass(frozen=True)
class ContextQuota:
    kb_summaries: tuple[str, ...] = ()
    principle_rules: tuple[str, ...] = ()
    primitive_table: tuple[str, ...] = ()
    diagnosis_summary: str = ""
    attribution_summary: str = ""

    def render(self) -> str:
        sections = []
        if self.kb_summaries:
            sections.append("KB summaries\n- " + "\n- ".join(self.kb_summaries))
        if self.principle_rules:
            sections.append("Offline principles\n- " + "\n- ".join(self.principle_rules))
        if self.primitive_table:
            rows = (_TABLE_HEADER, *self.primitive_table, _SCALE_CONTRACT)
            sections.append("Dimensionless primitive contract\n" + "\n".join(rows))
        if self.diagnosis_summary:
            sections.append("Outer dev gaps to R_layer\n" + self.diagnosis_summary)
        if self.attribution_summary:
            sections.append("Incumbent return-term attribution\n" + self.attribution_summary)
        return "\n\n".join(sections)


_CLUSTER_LABEL = re.compile(r"(?:tight|moderate)/(?:heterogeneous|uniform)/(?:spread|compact)")
_TERM_GROUPS = {
    "layer": ("layer",),
    "radial": ("radial", "depot", "radius"),
    "geometry": ("dist", "sav", "detour", "edge", "geom", "angle"),
    "capacity": ("cap", "slack", "demand", "load", "fill"),
    "progress": ("iter", "progress", "stagn", "phase"),
}


def build_context_quota(
    *,
    kb_summaries: Iterable[str] = (),
    principle_rules: Iterable[str] = (),
    include_math: bool = False,
    diagnosis: Mapping[str, Any] | None = None,
    attribution: Mapping[str, int] | None = None,
) -> ContextQuota:
    """Apply deterministic section limits before emitting generation context."""
    summaries = []
    for summary in kb_summaries:
        normalized = " ".join(summary.split())[:MAX_KB_SUMMARY_CHARS].rstrip()
        if normalized and normalized not in summaries:
            summaries.append(normalized)
        if len(summaries) == MAX_KB_SUMMARIES:
            break
    diagnostic_rows = []
    if include_math and diagnosis is not None:
        for row in diagnosis.get("slices", ())[:3]:
            label = row["cluster"]
            gap = row["mean_gap_to_R_layer"]
            if _CLUSTER_LABEL.fullmatch(label) and math.isfinite(gap):
                intensity = row.get("mean_layer_intensity")
                summary = f"{label}: {gap:+.1%}"[:55]
                if intensity is not None and math.isfinite(intensity):
                    summary += f", intensity {intensity:.3g}"
                diagnostic_rows.append(summary[:80])
    term_groups = (*_TERM_GROUPS, "constant", "other")
    term_summary = ", ".join(
        f"{name}={min(attribution[name], 9999)}"
        for name in term_groups if attribution is not None and attribution.get(name, 0) > 0
    ) if include_math else ""
    quota = ContextQuota(
        kb_summaries=tuple(summaries),
        principle_rules=strip_principle_rules(principle_rules),
        primitive_table=DIMENSIONLESS_PRIMITIVES if include_math else (),
        diagnosis_summary="\n".join(diagnostic_rows),
        attribution_summary=term_summary,
    )
    if include_math and (
        len(quota.primitive_table) > MAX_PRIMITIVES
        or len("\n".join((_TABLE_HEADER, *quota.primitive_table, _SCALE_CONTRACT))) > MAX_PRIMITIVE_TABLE_CHARS
    ):
        raise ValueError("Track B primitive table exceeds its item or character budget")
    if len(quota.render()) > MAX_CONTEXT_CHARS:
        raise ValueError("Track B context exceeds its fixed character budget")
    return quota


@dataclass(frozen=True)
class PruningResult:
    source: str
    nodes_before: int
    nodes_after: int
    dead_assignment_count: int
    intron_rate: float
    term_attribution: Mapping[str, int]


_REFLECTIVE_NAMES = frozenset({
    "dir", "eval", "exec", "globals", "locals", "vars", "getattr", "setattr",
    "currentframe", "_getframe", "f_locals", "f_trace", "settrace", "setprofile", "breakpoint",
})
_SCALAR_OPERATIONS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul}
_SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_MAX_FOLD_INTEGER_BITS = 63


def _safe_scalar(node: ast.AST, values: Mapping[str, int | float]) -> int | float | None:
    # Evaluation is limited to built-in numeric literals and earlier proven
    # literal-only locals. User operators, indexing, and calls can raise or mutate.
    if isinstance(node, ast.Constant):
        if type(node.value) is float or (type(node.value) is int and node.value.bit_length() <= _MAX_FOLD_INTEGER_BITS):
            return node.value
        return None
    if isinstance(node, ast.Name):
        return values.get(node.id)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _safe_scalar(node.operand, values)
        return None if value is None else -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp) and type(node.op) in _SCALAR_OPERATIONS:
        left, right = _safe_scalar(node.left, values), _safe_scalar(node.right, values)
        if left is not None and right is not None:
            try:
                result = _SCALAR_OPERATIONS[type(node.op)](left, right)
            except OverflowError:
                return None
            if type(result) is float or result.bit_length() <= _MAX_FOLD_INTEGER_BITS:
                return result
    return None


def _walk_function(function: ast.FunctionDef) -> Iterable[ast.AST]:
    remaining: list[ast.AST] = list(reversed(function.body))
    while remaining:
        node = remaining.pop()
        yield node
        if not isinstance(node, _SCOPE_NODES):
            remaining.extend(reversed(tuple(ast.iter_child_nodes(node))))


def _attribute_return_terms(tree: ast.Module) -> dict[str, int]:
    """Count structural score dependencies by primitive group."""
    result: Counter[str] = Counter()
    for function in (node for node in tree.body if isinstance(node, ast.FunctionDef)):
        definitions: dict[str, list[ast.AST]] = defaultdict(list)
        returns = []
        for node in _walk_function(function):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and node.value is not None:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        definitions[target.id].append(node.value)
            if isinstance(node, ast.Return) and node.value is not None:
                returns.append(node.value)
        seen: set[str] = set()
        while returns:
            term = returns.pop()
            for node in ast.walk(term):
                if isinstance(node, ast.Constant) and type(node.value) in (int, float):
                    result["constant"] += 1
                if not isinstance(node, ast.Name) or not isinstance(node.ctx, ast.Load) or node.id in seen:
                    continue
                seen.add(node.id)
                group = next(
                    (name for name, parts in _TERM_GROUPS.items() if any(part in node.id.casefold() for part in parts)),
                    None,
                )
                if group is not None:
                    result[group] += 1
                elif node.id not in definitions:
                    result["other"] += 1
                returns.extend(definitions.get(node.id, ()))
    return dict(sorted(result.items()))


def _dead_assignment_lines(function: ast.FunctionDef, lines: Sequence[str]) -> list[range]:
    nodes = tuple(ast.walk(function))
    if any(
        isinstance(node, (ast.Global, ast.Nonlocal, ast.ExceptHandler, ast.Match))
        or (node is not function and isinstance(node, _SCOPE_NODES))
        or (isinstance(node, ast.Name) and (node.id in _REFLECTIVE_NAMES or isinstance(node.ctx, ast.Del)))
        or (isinstance(node, ast.Attribute) and (node.attr in _REFLECTIVE_NAMES or node.attr.startswith("__")))
        for node in nodes
    ):
        return []
    loads = Counter(node.id for node in nodes if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load))
    stores = Counter(node.id for node in nodes if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store))
    bound_names = {node.arg for node in nodes if isinstance(node, ast.arg)}
    for node in nodes:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            bound_names.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
    known: dict[str, int | float] = {}
    candidates: list[tuple[ast.Assign, str]] = []
    for stmt in function.body:
        if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
            continue
        name = stmt.targets[0].id
        if stores[name] != 1 or name in bound_names:
            continue
        value = _safe_scalar(stmt.value, known)
        if value is None:
            continue
        known[name] = value
        start, stop = stmt.lineno - 1, stmt.end_lineno
        if lines[start][:stmt.col_offset].strip():
            continue
        suffix = lines[stop - 1].encode("utf-8")[stmt.end_col_offset:].decode("utf-8").strip()
        if not suffix or suffix.startswith("#"):
            candidates.append((stmt, name))
    removed = []
    for stmt, name in reversed(candidates):
        if loads[name]:
            continue
        loads.subtract(node.id for node in ast.walk(stmt.value) if isinstance(node, ast.Name))
        removed.append(range(stmt.lineno - 1, stmt.end_lineno))
    dropped = {line for span in removed for line in span}
    surviving = next((stmt for stmt in function.body if stmt.lineno - 1 not in dropped), None)
    if surviving is None or (
        surviving is not function.body[0]
        and isinstance(surviving, ast.Expr)
        and isinstance(surviving.value, ast.Constant)
        and isinstance(surviving.value.value, str)
    ):
        # Keep the original local binding if deleting it would empty the
        # function or turn a bare string into the function's docstring.
        return []
    return removed


def prune_dead_variables(source: str) -> PruningResult:
    """Remove unused local numeric computations from validated hook source.

    The transform is conservative about control flow, dynamic lookups and
    potentially observable expressions. Original lines outside pruned
    assignments are preserved. It does not execute candidate code.
    """
    tree = ast.parse(source)
    lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n|$)", source)
    spans = [
        span
        for node in tree.body if isinstance(node, ast.FunctionDef)
        for span in _dead_assignment_lines(node, lines)
    ]
    removed = {line for span in spans for line in span}
    pruned_source = "".join(line for index, line in enumerate(lines) if index not in removed)
    pruned = ast.parse(pruned_source) if spans else tree
    before = sum(1 for _ in ast.walk(tree))
    after = sum(1 for _ in ast.walk(pruned))
    return PruningResult(
        source=pruned_source,
        nodes_before=before,
        nodes_after=after,
        dead_assignment_count=len(spans),
        intron_rate=(before - after) / before,
        term_attribution=_attribute_return_terms(pruned),
    )
