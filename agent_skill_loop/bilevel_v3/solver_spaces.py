"""Canonical configuration spaces and neutral successive-halving programs."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from itertools import product
from types import MappingProxyType


_EVOLVABLE_OPTIONS = {
    "cvrp": {
        "destroy": ("string_sisr", "radial_random"),
        "recreate": ("regret_blink", "greedy_best_insert"),
        "local_search": ("full_cross_route", "intra_2opt_only"),
        "infeasible_excursion": ("adaptive_penalty", "strict_feasible"),
    },
    "tsp": {
        "candidate_graph": ("alpha_1tree", "geometric_knn"),
        "local_search": ("two_three_or_opt", "two_or_opt", "two_opt_only"),
        "perturbation": ("gls_double_bridge", "gls_only"),
    },
    "online_bin_packing": {
        "action_space": ("anyfit", "open_aware"),
        "guard_mode": ("none", "tight_guard", "relaxed_guard"),
        "feature_profile": ("full_complementary", "residual_only"),
    },
}


def normalize_problem_family(task: str) -> str:
    if not isinstance(task, str):
        raise ValueError("problem family must be a string")
    family = task.strip().lower()
    if family == "obp":
        family = "online_bin_packing"
    if family not in _EVOLVABLE_OPTIONS:
        raise ValueError(f"unknown problem family: {task!r}")
    return family


def _local_only_cvrp() -> Iterable[dict[str, str]]:
    for local_search in _EVOLVABLE_OPTIONS["cvrp"]["local_search"]:
        yield {
            "destroy": "none",
            "recreate": "none",
            "local_search": local_search,
            "infeasible_excursion": "strict_feasible",
        }


def _evolvable(family: str, slots: Mapping[str, str]) -> bool:
    if not isinstance(slots, Mapping):
        raise ValueError("solver slots must be an object")
    options = _EVOLVABLE_OPTIONS[family]
    if slots.keys() == options.keys() and all(slots[key] in values for key, values in options.items()):
        return True
    if family == "cvrp" and any(slots == local_only for local_only in _local_only_cvrp()):
        return False
    raise ValueError(f"illegal {family} solver slots: {dict(slots)!r}")


@dataclass(frozen=True)
class SolverConfig:
    problem_family: str
    slots: Mapping[str, str] = field(hash=False)
    evolvable: bool
    config_id: str = field(init=False)

    def __post_init__(self) -> None:
        family = normalize_problem_family(self.problem_family)
        if self.evolvable is not _evolvable(family, self.slots):
            raise ValueError("evolvable flag does not match solver slots")
        canonical = {key: self.slots[key] for key in _EVOLVABLE_OPTIONS[family]}
        config_id = "__".join((family, *(f"{key}={value}" for key, value in canonical.items())))
        object.__setattr__(self, "problem_family", family)
        object.__setattr__(self, "slots", MappingProxyType(canonical))
        object.__setattr__(self, "config_id", config_id)

    def to_dict(self) -> dict:
        return {
            "problem_family": self.problem_family,
            "slots": dict(self.slots),
            "evolvable": self.evolvable,
            "config_id": self.config_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping) -> SolverConfig:
        config = cls(data["problem_family"], data["slots"], data["evolvable"])
        if data.get("config_id", config.config_id) != config.config_id:
            raise ValueError("config_id does not match solver slots")
        return config


def slot_schema(task: str) -> dict:
    """Describe the Cartesian space and any standalone, non-evolvable configurations."""
    family = normalize_problem_family(task)
    return {
        "evolvable_slots": dict(_EVOLVABLE_OPTIONS[family]),
        "non_evolvable_configs": list(_local_only_cvrp()) if family == "cvrp" else [],
    }


def validate_solver_config(task: str, slots: Mapping[str, str]) -> SolverConfig:
    family = normalize_problem_family(task)
    return SolverConfig(family, slots, _evolvable(family, slots))


def enumerate_legal_configs(task: str) -> list[SolverConfig]:
    family = normalize_problem_family(task)
    options = _EVOLVABLE_OPTIONS[family]
    configs = [
        SolverConfig(family, dict(zip(options, values, strict=True)), True)
        for values in product(*options.values())
    ]
    if family == "cvrp":
        configs.extend(SolverConfig(family, slots, False) for slots in _local_only_cvrp())
    return configs


def champion_config(task: str) -> SolverConfig:
    family = normalize_problem_family(task)
    if family == "online_bin_packing":
        return validate_solver_config(family, {
            "action_space": "open_aware",
            "guard_mode": "relaxed_guard",
            "feature_profile": "full_complementary",
        })
    return enumerate_legal_configs(family)[0]


def repair_proposed_configs(
    task: str, raw_proposals, min_count: int = 6, max_count: int = 8,
) -> list[SolverConfig]:
    """Keep distinct legal proposals and deterministically fill a short proposal list."""
    family = normalize_problem_family(task)
    legal = enumerate_legal_configs(family)
    if not 1 <= min_count <= max_count <= len(legal):
        raise ValueError("invalid proposal count bounds")
    retained: dict[str, SolverConfig] = {}
    proposals = raw_proposals if isinstance(raw_proposals, (list, tuple)) else ()
    for raw in proposals:
        if isinstance(raw, SolverConfig):
            raw = raw.to_dict()
        if not isinstance(raw, Mapping):
            continue
        try:
            if normalize_problem_family(raw.get("problem_family", family)) != family:
                continue
            config = validate_solver_config(family, raw.get("slots", raw))
        except ValueError:
            continue
        retained.setdefault(config.config_id, config)
        if len(retained) == max_count:
            break
    for config in (champion_config(family), *legal):
        if len(retained) >= min_count:
            break
        retained.setdefault(config.config_id, config)
    return list(retained.values())


def neutral_probe_program(task: str, config: SolverConfig) -> str:
    family = normalize_problem_family(task)
    if config.problem_family != family:
        raise ValueError("probe problem family does not match solver configuration")
    if family == "cvrp":
        from agent_skill_loop.interface_design.cvrp_sisr_v2 import CLASSIC_SISR_V2_PROGRAM

        return CLASSIC_SISR_V2_PROGRAM
    if family == "tsp":
        from agent_skill_loop.interface_design.tsp_v2 import CLASSIC_TSP_V2_PROGRAM

        return CLASSIC_TSP_V2_PROGRAM

    from agent_skill_loop.interface_design.obp_v2 import HOOK_ARGS, compile_obp_v2_program

    expression = "-after_norm"
    full = config.slots["feature_profile"] == "full_complementary"
    if full:
        expression += " + 0.35 * match_tight_after + 0.15 * match_wide_after - 0.25 * surv_after"
    if config.slots["action_space"] == "open_aware":
        expression += " - 0.5 * is_new_bin"
    source = f"def score_bins({', '.join(HOOK_ARGS)}):\n"
    if full:
        source += "    exact = after_norm <= 1e-12\n"
        expression = f"np.where(exact, 3.0, {expression})"
    source += f"    return {expression}\n"
    compile_obp_v2_program(source, action_space=config.slots["action_space"])
    return source
