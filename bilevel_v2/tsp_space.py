"""Extended orthogonal TSP macro-paradigm solver space (backwards-compatible with V3)."""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import product
from types import MappingProxyType
from typing import Mapping


TSP_V2_OPTIONS = {
    "init": ("single_start", "multi_start_diverse"),
    "candidate_graph": ("alpha_1tree", "geometric_knn"),
    "local_search": ("two_or_opt", "two_three_or_opt", "adaptive_depth"),
    "paradigm": ("gls", "ils"),
    "perturbation": ("standard_kick", "guided_kick"),
}


@dataclass(frozen=True)
class TspV2Config:
    slots: Mapping[str, str] = field(hash=False)
    config_id: str = field(init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.slots, Mapping):
            raise ValueError("slots must be a mapping")
        if set(self.slots.keys()) != set(TSP_V2_OPTIONS.keys()):
            raise ValueError(f"invalid TSP v2 slots keys: {sorted(self.slots.keys())}")
        canonical = {}
        for k, allowed in TSP_V2_OPTIONS.items():
            v = self.slots[k]
            if v not in allowed:
                raise ValueError(f"illegal value {v!r} for slot {k!r}")
            canonical[k] = v
        # Keep only algorithmically coherent combinations:
        # GLS always uses its penalty hook; guided_kick specifically directs ILS cuts.
        if canonical["paradigm"] == "gls" and canonical["perturbation"] == "guided_kick":
            raise ValueError("guided_kick is only valid with paradigm='ils'")
        cid = "tspv2__" + "__".join(f"{k}={v}" for k, v in canonical.items())
        object.__setattr__(self, "slots", MappingProxyType(canonical))
        object.__setattr__(self, "config_id", cid)

    def to_dict(self) -> dict:
        return {"problem_family": "tsp", "engine": "bilevel_v2", "slots": dict(self.slots), "config_id": self.config_id}

    @classmethod
    def from_dict(cls, data: Mapping) -> "TspV2Config":
        cfg = cls(data["slots"])
        if data.get("config_id", cfg.config_id) != cfg.config_id:
            raise ValueError("config_id mismatch")
        return cfg


def enumerate_tsp_v2_configs() -> list[TspV2Config]:
    out = []
    keys = list(TSP_V2_OPTIONS.keys())
    for vals in product(*(TSP_V2_OPTIONS[k] for k in keys)):
        d = dict(zip(keys, vals))
        if d["paradigm"] == "gls" and d["perturbation"] == "guided_kick":
            continue
        out.append(TspV2Config(d))
    return out


def default_math_ils_config() -> TspV2Config:
    return TspV2Config({
        "init": "multi_start_diverse",
        "candidate_graph": "alpha_1tree",
        "local_search": "adaptive_depth",
        "paradigm": "ils",
        "perturbation": "guided_kick",
    })
