"""Pinned knowledge-card discovery and audited full-card reads."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from pathlib import Path

from research_agent.contracts import utc_now
from research_agent.tools.kb_tools import KnowledgeBaseTool

from .solver_spaces import normalize_problem_family


DEFAULT_KB_RELEASE_ID = "20261209-bilevel-prior-kb-v3"
DEFAULT_KB_MANIFEST_SHA256 = "759118fdec62e643bd675cdb0f4aa1795345de3a50f71c869db7fdefa3d9a9f5"
DEFAULT_KB_RELEASE_DIR = Path("knowledge_store/releases") / DEFAULT_KB_RELEASE_ID


class KbAdapter:
    def __init__(
        self,
        run_dir: str | Path,
        *,
        release_dir: str | Path = DEFAULT_KB_RELEASE_DIR,
        release_id: str = DEFAULT_KB_RELEASE_ID,
        manifest_sha256: str = DEFAULT_KB_MANIFEST_SHA256,
    ) -> None:
        path = Path(release_dir).resolve(strict=True)
        self.kb_tool = KnowledgeBaseTool(
            Path(run_dir),
            kb_store_path=path,
            pinned_release_id=release_id,
            pinned_manifest_sha256=manifest_sha256,
        )
        self.release_id = self.kb_tool.release_id
        self.manifest_sha256 = self.kb_tool.manifest_sha256
        self.release_dir = self.kb_tool.release_dir
        self.log_path = self.kb_tool.log_path
        self._hashes = {
            item["path"]: item["sha256"] for item in self.kb_tool.manifest["files"]
        }
        self._cards = self._load_catalog()

    def _verified_json(self, relative: str) -> dict:
        data = (self.release_dir / relative).read_bytes()
        if hashlib.sha256(data).hexdigest() != self._hashes.get(relative):
            raise ValueError(f"KB digest mismatch: {relative}")
        return json.loads(data)

    def _load_catalog(self) -> dict:
        cards = {}
        for entry in self._verified_json("index.json")["entries"]:
            if not any(tag.startswith("bilevel_card:") for tag in entry.get("tags", ())):
                continue
            entry_id = entry["id"]
            attributes = entry.get("attributes") or {}
            if "bilevel_meta" not in attributes:
                relative = entry.get("metadata_path") or f"entries/{entry_id}.json"
                attributes = self._verified_json(relative).get("attributes", {})
            meta = attributes["bilevel_meta"]
            family = normalize_problem_family(meta["problem_family"])
            cards[entry_id] = (family, {
                "id": entry_id,
                "card_role": meta["card_role"],
                "slot": meta.get("slot"),
                "option_value": meta.get("option_value"),
                "evolvable": meta["evolvable"],
                "title": entry["title"],
                "summary": entry["summary"],
                "failure_symptoms": tuple(meta.get("failure_symptoms", ())),
            })
        return cards

    def list_card_catalog(self, problem_family: str) -> list[dict]:
        family = normalize_problem_family(problem_family)
        return [
            {**card, "failure_symptoms": list(card["failure_symptoms"])}
            for _, (card_family, card) in sorted(self._cards.items())
            if card_family == family
        ]

    def _log(self, op: str, **fields) -> None:
        row = {
            "timestamp": utc_now(),
            "op": op,
            "release_id": self.release_id,
            "manifest_sha256": self.manifest_sha256,
            **fields,
        }
        with self.log_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    def fetch_cards(
        self, card_ids: Iterable[str], *, purpose: str = "fetch_cards",
    ) -> list[dict]:
        if isinstance(card_ids, str):
            raise ValueError("card_ids must be an iterable of card ID strings")
        ids = list(card_ids)
        for card_id in ids:
            if not isinstance(card_id, str) or card_id not in self._cards:
                raise ValueError(f"unknown bilevel card: {card_id!r}")
        cards = []
        for card_id in ids:
            entry = self.kb_tool.read(entry_id=card_id)["entry"]
            attributes = entry["attributes"]
            if "bilevel_meta" not in attributes:
                index_entry = next(
                    item for item in self._verified_json("index.json")["entries"]
                    if item["id"] == card_id
                )
                relative = index_entry.get("metadata_path") or f"entries/{card_id}.json"
                attributes = self._verified_json(relative)["attributes"]
            cards.append({
                "id": entry["id"],
                "title": entry["title"],
                "bilevel_meta": attributes["bilevel_meta"],
                "body": entry["body"],
                "attributes": attributes,
            })
        self._log("fetch_cards", card_ids=ids, purpose=purpose)
        return cards

    def search_boundary_cards(self, problem_family: str, symptoms: Iterable[str]) -> list[dict]:
        family = normalize_problem_family(problem_family)
        if isinstance(symptoms, str):
            raise ValueError("symptoms must be an iterable of symptom strings")
        symptom_set = set(symptoms)
        matches = []
        for card in self.list_card_catalog(family):
            if card["card_role"] == "boundary_physics":
                count = len(symptom_set.intersection(card["failure_symptoms"]))
                if count:
                    matches.append((-count, card["id"]))
        matched_ids = [card_id for _, card_id in sorted(matches)]
        cards = self.fetch_cards(matched_ids, purpose="search_boundary_cards")
        self._log(
            "search_boundary_cards",
            problem_family=family,
            symptoms=sorted(symptom_set),
            matched_card_ids=matched_ids,
        )
        return cards


BilevelKBAdapter = KbAdapter
