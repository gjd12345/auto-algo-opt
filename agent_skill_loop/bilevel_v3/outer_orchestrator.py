"""Development-only outer configuration search and inner hook evolution."""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
import time
from pathlib import Path

from agent_skill_loop.client import ProviderFailure, load_local_env
from agent_skill_loop.file_lock import exclusive_file_lock
from agent_skill_loop.path_guards import validate_output_path, validate_public_input_path

from .budget_ledger import BilevelBudgetLedger
from .evaluation_worker import DEFAULT_EVAL_TIMEOUT_S, DevEvaluationWorker, EvaluationTimeout
from .kb_adapter import (
    DEFAULT_KB_MANIFEST_SHA256, DEFAULT_KB_RELEASE_DIR, DEFAULT_KB_RELEASE_ID, KbAdapter,
)
from .obp_dedup import (
    FIXED_TEMPERATURE, RECENT_SKELETONS, TEMPERATURE_WINDOW,
    ObpDedupSwitches, adaptive_temperature, select_parents, skeleton,
)
from .prompt_safety import contains_frozen_name
from .program_validation import normalize_cvrp_program
from .solver_spaces import (
    SolverConfig, enumerate_legal_configs, neutral_probe_program,
    normalize_problem_family, repair_proposed_configs, slot_schema, validate_solver_config,
)
from .task_adapters import (
    build_stagnation_diagnostics, compile_configured_program, compute_dev_profile,
    evaluate_dev, hook_signatures,
)

_SH = {"cvrp": (50, 3, 120), "tsp": (40, 2, 100), "online_bin_packing": (None, 3, None)}
_WINDOWS = {"cvrp": 20, "tsp": 15, "online_bin_packing": 15}
_EVAL_ERRORS = (ValueError, TypeError, ArithmeticError, RuntimeError, IndexError)
_PROGRAM_ERRORS = (*_EVAL_ERRORS, SyntaxError)
_FENCE = chr(96) * 3
_REPAIR_STATUSES = {"compile_error", "runtime_error", "nonfinite_score", "timeout"}
_RUN_ARTIFACTS = (
    "bilevel.lock",
    "checkpoint_state.json", "checkpoint_state.tmp", "archive.json", "archive.tmp",
    "snapshots.json", "snapshots.tmp", "run_manifest.json", "run_manifest.tmp",
    "events.jsonl", "kb_events.jsonl", "agent_artifacts", "agent_artifacts/kb_events.jsonl",
)


def guard_run_output_paths(run_dir, *, guard=validate_output_path):
    run_dir = guard(run_dir)
    ledger = guard(run_dir / "budget.sqlite3")
    for suffix in ("-wal", "-shm", "-journal"):
        guard(ledger.with_name(ledger.name + suffix))
    for artifact in _RUN_ARTIFACTS:
        guard(run_dir / artifact)
    return run_dir


def load_dev_suite(task):
    """Use the frozen loaders' development role exclusively."""
    family = normalize_problem_family(task)
    if family == "cvrp":
        from agent_skill_loop.interface_design.cvrp_sisr_v2 import DEV_SUITE, load_generated_suite
        return load_generated_suite(DEV_SUITE)
    if family == "tsp":
        from tools.eval_tsp_quality import DEV_SUITE, load_tsp_quality_suite
        return load_tsp_quality_suite(DEV_SUITE)
    from agent_skill_loop.interface_design.obp_v2 import DEV_SUITE, load_obp_v2_stream_suite
    return load_obp_v2_stream_suite(DEV_SUITE)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def archive_sha256(archive):
    return hashlib.sha256(_json(archive).encode("utf-8")).hexdigest()


def _finite_score(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _atomic_json(path, value):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    for attempt in range(10):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.025 * (attempt + 1))


def _json_reply(content):
    text = (content or "").strip()
    decoder = json.JSONDecoder()
    objects = []
    end = 0
    for match in re.finditer(r"[{\[]", text):
        if match.start() < end:
            continue
        try:
            value, end = decoder.raw_decode(text, match.start())
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            objects.append(value)
    if len(objects) != 1:
        raise ValueError("expected_one_outer_json_object")
    return objects[0]


def _live_reply(prompt, seed, key, usage, *, temperature=FIXED_TEMPERATURE):
    from tools.run_quality_evolution import ENDPOINT, MODEL, http_post_with_deadline

    payload = {
        "model": MODEL, "seed": seed, "temperature": temperature, "max_tokens": 3072,
        "thinking": {"type": "disabled"},
        "messages": [{"role": "user", "content": prompt}],
    }
    status, body = http_post_with_deadline(
        ENDPOINT, {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json.dumps(payload).encode("utf-8"), 90.0,
    )
    usage["status"] = status
    if status != 200:
        raise ProviderFailure("provider_http_status", status=status)
    try:
        response = json.loads(body)
        choices = response.get("choices") if isinstance(response, dict) else None
        if not isinstance(choices, list) or not choices:
            raise ValueError("invalid_provider_choices")
        message = choices[0]["message"]
        content = message["content"]
        if not isinstance(content, str) or not content.strip():
            raise ValueError("invalid_provider_content")
        try:
            content.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("invalid_provider_content") from exc
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ProviderFailure("invalid_provider_envelope", status=status) from exc
    tokens = response.get("usage")
    if isinstance(tokens, dict):
        for field, name in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
            count = tokens.get(field)
            if type(count) is int and count >= 0:
                usage[name] = count
    return content


def _slots(proposal, task):
    if not isinstance(proposal, dict):
        raise ValueError("expected_solver_config_object")
    if normalize_problem_family(proposal.get("problem_family", task)) != task:
        raise ValueError("solver_config_problem_mismatch")
    return proposal.get("slots", proposal)


def _normalize_program(task, content):
    block = re.search(_FENCE + r"(?:python|py)?[ \t]*\r?\n(.*?)" + _FENCE, content, re.I | re.S)
    source = (block[1] if block else content).strip()
    if task == "tsp":
        from agent_skill_loop.interface_design.tsp_v2 import TSP_V2_TEMPLATE_KEY
        from tools.run_tsp_v2_evolution import _canonical_program
        source = _canonical_program(source, TSP_V2_TEMPLATE_KEY)
    elif task == "online_bin_packing":
        from tools.run_obp_v2_evolution import _normalize_program as normalize_obp
        source = normalize_obp(source, "anyfit")
    else:
        return normalize_cvrp_program(source, hook_signatures(task))
    return ast.unparse(ast.parse(source)) + "\n"


def _rank(metrics):
    return (metrics["score"], metrics.get("max_over_bf_deficit", 0),
            metrics.get("shift_safety_regression", 0))


def _numeric(metrics):
    return {key: value for key, value in metrics.items()
            if type(value) in (int, float) and math.isfinite(value)}


def _failure(exc):
    if isinstance(exc, EvaluationTimeout):
        return "timeout"
    message = str(exc).casefold()
    return "nonfinite_score" if "nonfinite" in message or "non-finite" in message else "runtime_error"


class _Search:
    def __init__(self, task, suite, run_dir, ledger, kb, identity, eval_workers, reply, model, *, eval_worker,
                 obp_dedup=ObpDedupSwitches()):
        self.task, self.suite, self.run_dir = task, suite, run_dir
        self.ledger, self.kb, self.identity = ledger, kb, identity
        self.eval_workers, self.reply, self.model = eval_workers, reply, model
        self.eval_worker = eval_worker
        self.obp_dedup = obp_dedup
        self.catalog = kb.list_card_catalog(task)
        self.cards = {card["id"]: card for card in self.catalog}
        self.profile = compute_dev_profile(task, suite)
        self.checkpoint = run_dir / "checkpoint_state.json"
        self.state = dict(
            identity=identity, cold_start_complete=False, cold_start_retry=False, proposals=[],
            sh={"r1": [], "r2": [], "complete": False, "winner": None}, active_config=None,
            activated_card_ids=[], restart_guidance="", archive=[], history=[], events=[],
            snapshots={}, pending_call=None, inner_evaluations=0, last_intervention_attempt=0,
            search_complete=False, archive_sha256=None,
        )
        if obp_dedup.skeleton_prompt:
            self.state["obp_skeletons"] = {}
        if obp_dedup.diversity_parents:
            self.state["obp_first_charged_b"] = {}

    @property
    def _formal_budget_required(self):
        return self.obp_dedup.enabled and not self.identity["mock"]

    def _save(self):
        self.state["budget"] = self.ledger.snapshot()
        _atomic_json(self.checkpoint, self.state)
        _atomic_json(self.run_dir / "snapshots.json", self.state["snapshots"])
        _atomic_json(self.run_dir / "archive.json", {
            "identity": self.identity, "entries": self.state["archive"], "sh": self.state["sh"],
            "active_config": self.state["active_config"],
        })

    def _event(self, name, **fields):
        self.state["events"].append({"event": name, **fields})

    def _best(self, config_id=None):
        rows = (row for row in self.state["archive"]
                if row["solver_config"]["evolvable"]
                and (config_id is None or row["solver_config"]["config_id"] == config_id))
        return min(rows, key=lambda row: _rank(row["dev_metrics"]), default=None)

    def _snapshots(self):
        budget = self.ledger.snapshot()
        counter = "inner" if budget["stage"] == "stage1_separate_outer" else "total"
        cap, used = budget[counter + "_cap"], budget[counter + "_used"]
        for milestone in sorted({cap // 3, cap // 2, cap} - {0}):
            if used >= milestone and str(milestone) not in self.state["snapshots"]:
                self.state["snapshots"][str(milestone)] = {
                    "milestone": milestone, "counter": counter, "budget": budget, "best": self._best(),
                }

    def _mock(self, purpose, attempt):
        if purpose.startswith("outer_cold_start"):
            configs = enumerate_legal_configs(self.task)
            return _json({
                "solver_configs": [dict(configs[i * len(configs) // 8].slots) for i in range(8)],
                "math_card_ids": [c["id"] for c in self.catalog if c["card_role"] == "math_structure"][:1],
                "boundary_card_ids": [c["id"] for c in self.catalog if c["card_role"] == "boundary_physics"][:1],
                "rationale": "Deterministic catalog sample.",
            })
        if purpose.startswith("outer_"):
            active = self.state["active_config"]["config_id"]
            ranked = sorted(self.state["archive"], key=lambda row: _rank(row["dev_metrics"]))
            alternative = next((row["solver_config"]["slots"] for row in ranked
                                if row["solver_config"]["config_id"] != active), None)
            if alternative is None:
                alternative = next(dict(config.slots) for config in enumerate_legal_configs(self.task)
                                   if config.evolvable and config.config_id != active)
            return _json({
                "add_card_ids": [c["id"] for c in self.catalog
                                 if c["id"] not in self.state["activated_card_ids"]][:1],
                "propose_config_switch": alternative,
            })
        config = SolverConfig.from_dict(self.state["active_config"])
        tree = ast.parse(neutral_probe_program(self.task, config))
        # Keep source distinct across the full mock budget without unbounded scores.
        coefficient = (1 - 1 / (attempt + 1)) * (-1 if attempt % 2 else 1)
        for fn in tree.body:
            ret = fn.body[-1]
            arg = ast.Name(id=fn.args.args[0].arg, ctx=ast.Load())
            ret.value = ast.BinOp(ret.value, ast.Add(), ast.BinOp(ast.Constant(coefficient), ast.Mult(), arg))
        return ast.unparse(tree) + "\n"

    def _request_temperature(self, purpose, previous):
        expected = FIXED_TEMPERATURE
        if purpose == "inner_evolve":
            expected = adaptive_temperature([row["status"] == "duplicate_source"
                                             for row in self.state["history"][-TEMPERATURE_WINDOW:]])
        if previous is not None and previous.get("temperature") != expected:
            raise ValueError("bilevel_pending_temperature_mismatch")
        return expected

    def _request(self, purpose, prompt):
        if contains_frozen_name(prompt):
            self._event("leakage_filtered", field="outbound_prompt", purpose=purpose)
            self._save()
            raise ValueError("frozen_name_in_outbound_prompt")
        before = self.ledger.snapshot()["total_used"]
        previous = self.state["pending_call"]
        pending = {"purpose": purpose, "attempt": None, "before": before,
                   "status": "inflight", "content": None}
        if self.obp_dedup.adaptive_temperature:
            if previous is not None and (previous["purpose"], previous["before"]) != (purpose, before):
                raise ValueError("bilevel_pending_request_mismatch")
            pending["temperature"] = self._request_temperature(purpose, previous)
        self.state["pending_call"] = pending
        self._save()
        slot = self.ledger.reserve(purpose=purpose, problem=self.task, attempt=before + 1, model=self.model)
        if slot is None:
            self.state["pending_call"] = None
            self._save()
            return None
        pending["attempt"] = slot.index
        self.ledger.mark_sent(slot)
        started = time.perf_counter()
        usage = {}
        reply_options = {"temperature": pending["temperature"]} if "temperature" in pending else {}
        try:
            content = (self._mock(purpose, slot.index) if self.reply is None else
                       self.reply(prompt, self.identity["seed"] * 1009 + slot.index, usage, **reply_options))
            if not isinstance(content, str) or not content.strip():
                raise ValueError("empty_reply")
        except (ProviderFailure, OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            code = exc.error_code if isinstance(exc, ProviderFailure) else type(exc).__name__
            if isinstance(exc, ProviderFailure) and exc.status is not None:
                usage["status"] = exc.status
            usage["error_code"] = code
            pending["status"] = "failed"
        else:
            usage["response_text"] = content
            pending.update(status="response", content=content)
        elapsed = time.perf_counter() - started
        self.ledger.finish(slot, pending["status"], elapsed_seconds=elapsed, **usage)
        self._save()
        return pending

    def _complete(self, call, **fields):
        if "temperature" in call:
            fields["temperature"] = call["temperature"]
        self._event("request_applied", purpose=call["purpose"], attempt=call["attempt"],
                    transport_status=call["status"], **fields)
        self.state["pending_call"] = None
        self._snapshots()
        self._save()

    def _activate(self, ids, role=None):
        if not isinstance(ids, list):
            return
        active = self.state["activated_card_ids"]
        for card_id in ids:
            if isinstance(card_id, str) and card_id in self.cards and card_id not in active:
                if role is None or self.cards[card_id]["card_role"] == role:
                    active.append(card_id)

    def _cold_prompt(self):
        return (
            "Return a JSON object with solver_configs (6 to 8 distinct legal slot objects), "
            "math_card_ids, boundary_card_ids, and rationale. Use card IDs from the catalog.\n"
            + _json({"dev_profile": self.profile, "card_catalog": self.catalog,
                     "legal_slot_schema": slot_schema(self.task),
                     "legal_slot_combinations": [dict(c.slots) for c in enumerate_legal_configs(self.task)]})
        )

    def _outer_payload(self, result):
        if result["status"] == "response":
            try:
                return _json_reply(result["content"])
            except ValueError:
                self._event("outer_parse_error", purpose=result["purpose"], attempt=result["attempt"])
        return {}

    def _cold_result(self, result):
        payload = self._outer_payload(result)
        raw = payload.get("solver_configs", payload.get("proposals"))
        raw = raw if isinstance(raw, list) else []
        cleaned = []
        for proposal in raw:
            try:
                config = validate_solver_config(self.task, _slots(proposal, self.task))
            except (ValueError, TypeError):
                continue
            cleaned.append(dict(config.slots))
        if (not cleaned and result["purpose"] == "outer_cold_start"
                and self.ledger.snapshot()["outer_remaining"] > 0):
            self.state["cold_start_retry"] = True
            self._complete(result, result="retry")
            return
        repaired = repair_proposed_configs(self.task, cleaned)
        if cleaned != [dict(config.slots) for config in repaired] or len(cleaned) != len(raw):
            self._event("outer_validation_repair", raw_count=len(raw), repaired_count=len(repaired))
        self._activate(payload.get("math_card_ids"), "math_structure")
        self._activate(payload.get("boundary_card_ids"), "boundary_physics")
        self.state["proposals"] = [cfg.to_dict() for cfg in repaired]
        self.state["cold_start_complete"] = True
        rationale = payload.get("rationale")
        self._complete(result, result="proposals_ready",
                       rationale=rationale if isinstance(rationale, str) else "")

    def _evaluate(self, config, program, *, round_number=2):
        r1, _, r2 = _SH[self.task]
        metrics = self.eval_worker.evaluate(
            config, _normalize_program(self.task, program),
            iterations=r1 if round_number == 1 else r2,
            stream_limit=16 if round_number == 1 and r1 is None else None,
            seed=self.identity["seed"], eval_workers=self.eval_workers,
        )
        if not math.isfinite(metrics["score"]):
            raise ValueError("nonfinite_score")
        # Keep the current process's representation identical to a resumed run.
        return json.loads(_json(metrics))

    def _archive(self, config, program, metrics, step, **generation_meta):
        program = _normalize_program(self.task, program)
        digest = hashlib.sha256(program.encode("utf-8")).hexdigest()
        rows = self.state["archive"]
        for row in rows:
            if row["solver_config"]["config_id"] != config.config_id:
                continue
            recorded = row.get("program_sha256") or hashlib.sha256(row["program"].encode("utf-8")).hexdigest()
            if recorded == digest:
                return "duplicate_source"
        rows.append({"solver_config": config.to_dict(), "program": program, "dev_metrics": metrics,
                     "program_sha256": digest, "eval_step": step, "generation_meta": generation_meta})
        if self.obp_dedup.diversity_parents:
            slots = self.state["obp_first_charged_b"].setdefault(config.config_id, {})
            # The search is synchronous, so the evaluation completes in the current charged slot.
            slots[digest] = self.ledger.snapshot()["total_used"]
        return "ok"

    def _sh_round(self, round_number, configs):
        leaderboard = self.state["sh"][f"r{round_number}"]
        done = {row["solver_config"]["config_id"] for row in leaderboard}
        for config in configs:
            if config.config_id in done:
                continue
            # Use the neutral source directly for the probe.
            program = neutral_probe_program(self.task, config)
            row = {"solver_config": config.to_dict()}
            try:
                metrics = self._evaluate(config, program, round_number=round_number)
                if round_number == 2:
                    step = 1 if self._formal_budget_required else 0
                    self._archive(config, _normalize_program(self.task, program), metrics, step,
                                  source="successive_halving")
                row["dev_metrics"] = metrics
            except _PROGRAM_ERRORS as exc:
                row["status"] = _failure(exc)
            leaderboard.append(row)
            self._save()
        proposal_order = {cfg["config_id"]: idx for idx, cfg in enumerate(self.state["proposals"])}
        leaderboard.sort(key=lambda row: (
            _rank(row["dev_metrics"]) if "dev_metrics" in row else (math.inf, 0, 0),
            0 if row["solver_config"]["slots"].get("feature_profile") == "full_complementary" else 1,
            proposal_order.get(row["solver_config"]["config_id"], 999),
            row["solver_config"]["config_id"],
        ))
        return leaderboard

    def _halving(self):
        sh = self.state["sh"]
        if sh["complete"]:
            return
        r1 = self._sh_round(1, [SolverConfig.from_dict(cfg) for cfg in self.state["proposals"]])
        _, count, _ = _SH[self.task]
        finalists = [SolverConfig.from_dict(row["solver_config"]) for row in r1
                     if "dev_metrics" in row and row["solver_config"]["evolvable"]][:count]
        r2 = self._sh_round(2, finalists)
        winner = next((row["solver_config"] for row in r2 if "dev_metrics" in row), None)
        if winner is None:
            raise RuntimeError("no_valid_evolvable_probe")
        sh.update(complete=True, winner=winner)
        if self._formal_budget_required:
            self.state["halving_complete"] = True
        self.state["active_config"] = winner
        self._save()

    def _inner_prompt(self, diagnostics):
        from tools.run_quality_evolution import EOH_DIRECTIVES

        config = SolverConfig.from_dict(self.state["active_config"])
        operator_ids = [card["id"] for card in self.catalog
                        if card["card_role"] == "atomic_operator"
                        and card["slot"] in config.slots
                        and config.slots[card["slot"]] == card["option_value"]]
        ids = list(dict.fromkeys([*operator_ids, *self.state["activated_card_ids"]]))
        cards = self.kb.fetch_cards(ids, purpose="inner_prompt") if ids else []
        card_text = {card["id"]: card["body"] for card in cards}
        signatures = "\n".join(f"def {name}({', '.join(args)}):"
                               for name, args in hook_signatures(self.task).items())
        dedup = getattr(self, "obp_dedup", None)
        candidates = [row for row in self.state["archive"]
                      if row["solver_config"]["config_id"] == config.config_id]
        if dedup and dedup.diversity_parents:
            slots = self.state["obp_first_charged_b"].get(config.config_id, {})
            elite = select_parents(candidates,
                                   first_charged_b=lambda row: slots[row["program_sha256"]])
        else:
            elite = sorted(candidates, key=lambda row: _rank(row["dev_metrics"]))[:4]
        parents = [{"program": row["program"], "dev_metrics": _numeric(row["dev_metrics"])}
                   for row in elite]
        if not parents:
            parents = [{"program": neutral_probe_program(self.task, config), "dev_metrics": None}]
        recent = self.state["history"][-8:]
        skeleton_context = {}
        if dedup and dedup.skeleton_prompt:
            stats = self.state["obp_skeletons"].get(config.config_id, {})
            skeletons = stats.get("distinct", {})
            newest = sorted(skeletons, key=lambda digest: skeletons[digest]["first_charged_b"],
                            reverse=True)[:RECENT_SKELETONS]
            skeleton_context["obp_skeleton_summary"] = {
                "instruction": "Generate a structurally distinct skeleton. New numeric coefficients "
                               "within a known skeleton can still be evaluated.",
                "recent": [{"skeleton_sha256": digest, "example": skeletons[digest]["example"][:600],
                            "count": skeletons[digest]["count"]} for digest in newest],
            }
        directive = tuple(EOH_DIRECTIVES)[len(self.state["history"]) % len(EOH_DIRECTIVES)]
        repair = recent[-1].get("repair_context") if recent else None
        semantics = ["Higher score = preferred for every hook."]
        if self.task == "online_bin_packing":
            semantics.extend((
                "score_bins: item_norm is the item size and rem_norm is the available capacity, both normalized "
                "by bin capacity. after_norm = rem_norm - item_norm is the residual in [0, 1]. Smaller is tighter "
                "and -after_norm ranks bins by Best-Fit. An exact fit (after_norm <= 1e-12) leaves zero waste "
                "and must score strictly above every non-exact fit.",
                "surv_before and surv_after are empirical P(X > r) for the residual r before and after placement. "
                "For a positive non-exact residual, larger surv_after means greater dead-zone risk and should "
                "lower the score. At after_norm == 0, surv_after == 1.0, so exempt exact fits from this penalty.",
                "match_tight_before, match_tight_after and match_wide_after are empirical probabilities that "
                "a future item closely fills the corresponding residual. Larger match_tight_after and "
                "match_wide_after favor complementary matches. delta_deadzone and delta_comp_pot are changes "
                "in dead-zone and complementary potential costs, respectively. More negative is better.",
                "mean_seen, std_seen and frac_large_seen are the mean, standard deviation and large-item fraction "
                "of the observed prefix. is_new_bin is 1.0 for opening a fresh bin and 0.0 for an existing bin.",
            ))
            if config.slots["feature_profile"] == "residual_only":
                semantics.append("Argument positions 3..12 are masked to read-only zero arrays. "
                                 "Only the exact dyadic arguments at positions 0:3 and is_new_bin at "
                                 "position 13 carry signal when available.")
            else:
                semantics.append("The full complementary feature profile exposes all feature columns.")
            if config.slots["action_space"] == "open_aware":
                semantics.append("Score proactive opening (is_new_bin) alongside feasible existing bins.")
            else:
                semantics.append("AnyFit scores feasible existing bins. A new bin opens only when "
                                 "no existing bin fits, so proactive opening is outside the scoring actions.")
        elif self.task == "cvrp":
            semantics.extend((
                "score_ruin_nodes: Larger removal_saving_norm, route_detour_norm and route_shell_excess "
                "favor removal.",
                "score_recreate_action: Larger regret2_norm means more urgent insertion. Larger delta_len_norm, "
                "marginal_detour_norm, radius_increase_norm and overload_frac mean higher insertion cost.",
            ))
        elif self.task == "tsp":
            semantics.append("score_penalize_edges: Larger edge_len_norm, alpha_norm, alpha_rank_u and "
                             "alpha_rank_v indicate more likely suboptimal edges to penalize. Using penalty_norm "
                             "in an increasing positive denominator damps repeated penalties.")
            if config.slots["candidate_graph"] == "geometric_knn":
                semantics.append("The dual columns alpha_norm, dual_gap_norm, alpha_rank_u and "
                                 "alpha_rank_v contain neutral sentinels.")
        numeric_diagnostics = {key: value for key, value in diagnostics.items()
                               if key not in {"symptoms", "symptom_tags"}}
        return (
            "Return Python source implementing these exact hook signatures.\n" + signatures
            + "\nEvery argument is already a finite, read-only 1D float64 NumPy array of identical length. "
              "Return a finite float64 vector with one score per input element.\n"
              "Never call np.asarray, .astype(), or any object method (including .sum(), .clip(), and "
              ".mean()). Do not use if, for, while, comprehensions, lambdas, or keyword arguments "
              "(including dtype=, nan=, a_min=, and a_max=).\n"
              "Allowed NumPy calls (positional arguments only): np.abs(x), np.sqrt(x), np.log1p(x), "
              "np.exp(x), np.tanh(x), np.maximum(a, b), np.minimum(a, b), np.clip(x, lo, hi), "
              "np.where(cond, a, b), np.mean(x), np.std(x), np.nan_to_num(x).\n"
              "Use bounded arithmetic, with no I/O or input mutation. Keep each function to 2 to 10 "
              "simple local assignments plus 1 return expression. Keep the submission to <= 300 AST "
              "nodes total. Submit only the required definitions, without imports or docstrings.\n"
            + ("Repair the supplied failed candidate using its error context.\n" if repair else "")
            + _json({
                "dev_diagnostics": numeric_diagnostics, "dev_profile": self.profile,
                "active_config": {**config.to_dict(),
                                  "operator_cards": [{"id": cid, "body": card_text[cid]} for cid in operator_ids]},
                "active_semantics": semantics,
                "elite_parents": parents,
                "evolution_directive": {"id": directive, "instruction": EOH_DIRECTIVES[directive]},
                "repair_context": repair,
                "recent_scores": [row["score"] for row in recent if "score" in row],
                "recent_failed_attempt_count": sum(row["status"] in _REPAIR_STATUSES for row in recent),
                **skeleton_context,
                "activated_cards": [{"id": cid, "body": card_text[cid]}
                                    for cid in self.state["activated_card_ids"] if cid not in operator_ids],
                "restart_guidance": self.state["restart_guidance"],
            })
        )

    def _record_failure(self, row, status, source, exc):
        row["status"] = status
        message = str(exc)[:512]
        fields = {"error_type": type(exc).__name__, "error_message": message, "program": source[:16_000]}
        for field, value in fields.items():
            if contains_frozen_name(value):
                fields[field] = "[filtered]"
                self._event("leakage_filtered", field=field, attempt=row["attempt"])
        row["repair_context"] = fields

    def _record_skeleton(self, config_id, row, digest, example, first_charged_b):
        stats = self.state["obp_skeletons"].setdefault(config_id, {"distinct": {}, "duplicate_count": 0})
        distinct = stats["distinct"]
        row["duplicate_skeleton"] = digest in distinct
        entry = distinct.setdefault(digest, {
            "example": example, "first_charged_b": first_charged_b, "count": 0,
        })
        entry["count"] += 1
        stats["duplicate_count"] += row["duplicate_skeleton"]

    def _inner_result(self, result):
        config = SolverConfig.from_dict(self.state["active_config"])
        row = {"attempt": result["attempt"], "status": "provider_error"}
        if "temperature" in result:
            row["temperature"] = result["temperature"]
        if result["status"] == "response":
            try:
                program = _normalize_program(self.task, result["content"])
                compile_configured_program(self.task, config, program)
            except _PROGRAM_ERRORS as exc:
                self._record_failure(row, "compile_error", result["content"], exc)
            else:
                known = {entry["program"] for entry in self.state["archive"]
                         if entry["solver_config"]["config_id"] == config.config_id}
                if contains_frozen_name(program):
                    self._record_failure(row, "compile_error", program, ValueError("frozen_name_in_program"))
                else:
                    if self.obp_dedup.skeleton_prompt:
                        digest, example = skeleton(program)
                        row["skeleton_sha256"] = digest
                    if program in known:
                        row["status"] = "duplicate_source"
                    else:
                        self.state["inner_evaluations"] += 1
                        row["eval_step"] = self.state["inner_evaluations"]
                        try:
                            metrics = self._evaluate(config, program)
                        except _EVAL_ERRORS as exc:
                            self._record_failure(row, _failure(exc), program, exc)
                        else:
                            row.update(_numeric(metrics))
                            row["status"] = self._archive(
                                config, program, metrics, row["eval_step"],
                                source=result["purpose"], attempt=result["attempt"],
                                activated_card_ids=list(self.state["activated_card_ids"]),
                            )
                            if self.obp_dedup.skeleton_prompt and row["status"] == "ok":
                                self._record_skeleton(config.config_id, row, digest, example, result["before"] + 1)
        self.state["history"].append(row)
        self._complete(result, result=row["status"])

    def _diagnostics(self):
        winner_id = self.state["sh"]["winner"]["config_id"]
        initial = next(entry for entry in self.state["archive"]
                       if entry["solver_config"]["config_id"] == winner_id
                       and entry["generation_meta"]["source"] == "successive_halving")
        baseline = {"status": "ok", **_numeric(initial["dev_metrics"])}
        diagnostics = build_stagnation_diagnostics(
            self.task, [baseline, *self.state["history"]], window=_WINDOWS[self.task],
        )
        best_metrics = self._best()["dev_metrics"]
        # Halving probes precede the first charged inner evaluation.
        first_best = min(0 if row["generation_meta"]["source"] == "successive_halving" else row["eval_step"]
                         for row in self.state["archive"]
                         if row["dev_metrics"]["score"] == best_metrics["score"])
        diagnostics["stagnation_window_length"] = self.state["inner_evaluations"] - first_best
        return {**diagnostics, "best_metrics": _numeric(best_metrics)}

    def _intervention(self, diagnostics):
        history = self.state["history"]
        window = _WINDOWS[self.task]
        elapsed = len(history) - self.state["last_intervention_attempt"]
        if elapsed < max(10, window // 2) or self.ledger.snapshot()["outer_remaining"] <= 0:
            return False
        recent = history[-window:]
        semantic_errors = sum(row["status"] in {"runtime_error", "nonfinite_score"} for row in recent)
        high_error_rate = len(recent) >= 5 and semantic_errors / len(recent) >= 0.4
        incumbent = self._best()
        metrics = incumbent["dev_metrics"]
        best_score = metrics["score"]
        stagnant = diagnostics["stagnation_window_length"] >= window
        below_bf = (self.task == "online_bin_packing" and len(history) >= window
                    and "best_fit_score" in metrics and best_score >= metrics["best_fit_score"])
        if not (stagnant or below_bf or high_error_rate):
            return False
        active = set(self.state["activated_card_ids"])
        symptoms = set(diagnostics.get("symptom_tags", diagnostics.get("symptoms", [])))
        if stagnant:
            symptoms.add("stagnation")
        if below_bf:
            symptoms.add("below_best_fit")
        matched = self.kb.search_boundary_cards(self.task, sorted(symptoms))
        prompt = (
            "Return JSON with add_card_ids, an optional propose_config_switch slot object, "
            "and a short restart_guidance string.\n"
            + _json({"dev_diagnostics": diagnostics, "active_config": self.state["active_config"],
                     "unactivated_cards": [c for c in self.catalog if c["id"] not in active],
                     "matched_boundary_card_ids": [c["id"] for c in matched if c["id"] not in active],
                     "legal_slot_schema": slot_schema(self.task)})
        )
        result = self._request("outer_stagnation_intervention", prompt)
        if result is None:
            return False
        self._intervention_result(result)
        return True

    def _switch(self, proposal, attempt):
        incumbent = self._best(self.state["active_config"]["config_id"])
        try:
            config = validate_solver_config(self.task, _slots(proposal, self.task))
        except (ValueError, TypeError):
            self._event("config_switch_rejected", reason="invalid_config", attempt=attempt)
            return
        if not config.evolvable or config.config_id == incumbent["solver_config"]["config_id"]:
            self._event("config_switch_rejected", reason="ineligible_config", attempt=attempt)
            return
        probes = []
        outcomes = {}
        for origin, program in (("incumbent", incumbent["program"]),
                                ("neutral", neutral_probe_program(self.task, config))):
            try:
                metrics = self._evaluate(config, program)
            except _PROGRAM_ERRORS as exc:
                outcomes[origin] = {"status": _failure(exc)}
            else:
                outcomes[origin] = {"status": "ok", "metrics": _numeric(metrics)}
                probes.append((program, metrics, origin))
        if not probes:
            self._event("config_switch_rejected", reason="no_valid_probe", attempt=attempt, probes=outcomes)
            return
        program, metrics, origin = min(probes, key=lambda probe: _rank(probe[1]))
        best_metrics = self._best()["dev_metrics"]
        proposed_rank, best_rank = _rank(metrics), _rank(best_metrics)
        incumbent_slots = incumbent["solver_config"]["slots"]
        accepted = proposed_rank < best_rank
        if proposed_rank == best_rank and self.task == "online_bin_packing":
            same_profile = config.slots["feature_profile"] == incumbent_slots["feature_profile"]
            no_gain_vs_best_fit = (
                "best_fit_score" in best_metrics and best_metrics["score"] >= best_metrics["best_fit_score"]
            )
            guard_tightening = (
                same_profile
                and incumbent_slots["guard_mode"] == "none"
                and config.slots["guard_mode"] in {"relaxed_guard", "tight_guard"}
                and config.slots["action_space"] == incumbent_slots["action_space"]
                and incumbent["dev_metrics"].get("max_over_bf_deficit", 0) > 0
                and any(
                    {"distribution_shift_regression", "over_opening"}.intersection(self.cards[card_id]["failure_symptoms"])
                    for card_id in self.state["activated_card_ids"]
                )
            )
            opening_unlock = (
                same_profile
                and incumbent_slots["guard_mode"] == "none"
                and incumbent_slots["action_space"] == "anyfit"
                and config.slots["action_space"] == "open_aware"
                and config.slots["guard_mode"] == "none"
                and config.slots["feature_profile"] == "full_complementary"
                and no_gain_vs_best_fit
            )
            feature_upgrade = (
                no_gain_vs_best_fit
                and incumbent_slots["feature_profile"] == "residual_only"
                and config.slots["feature_profile"] == "full_complementary"
                and config.slots["guard_mode"] != "tight_guard"
            )
            accepted = guard_tightening or opening_unlock or feature_upgrade
        if accepted:
            self._archive(config, program, metrics, self.state["inner_evaluations"],
                          source="config_switch", attempt=attempt, probe=origin)
            self.state["active_config"] = config.to_dict()
        self._event("config_switched" if accepted else "config_switch_rejected",
                    attempt=attempt, config_id=config.config_id,
                    incumbent_metrics=_numeric(best_metrics), probes=outcomes, winning_probe=origin,
                    quick_check_metrics=_numeric(metrics))

    def _intervention_result(self, result):
        payload = self._outer_payload(result)
        self.state["last_intervention_attempt"] = len(self.state["history"])
        self._activate(payload.get("add_card_ids"))
        guidance = payload.get("restart_guidance")
        if isinstance(guidance, str):
            if contains_frozen_name(guidance):
                self._event("leakage_filtered", field="restart_guidance", attempt=result["attempt"])
            else:
                self.state["restart_guidance"] = guidance[:2000]
        proposal = payload.get("propose_config_switch")
        if proposal is not None:
            self._switch(proposal, result["attempt"])
        self._complete(result, result="intervention_applied")

    def _restore(self):
        recorded = json.loads(self.checkpoint.read_text(encoding="utf-8"))
        if recorded["identity"] != self.identity:
            raise ValueError("bilevel_checkpoint_identity_mismatch")
        self.state = recorded
        self.state.setdefault("search_complete", False)
        self.state.setdefault("archive_sha256", None)
        if contains_frozen_name(self.state["restart_guidance"]):
            self.state["restart_guidance"] = ""
            self._event("leakage_filtered", field="restart_guidance")
        if self.state["search_complete"]:
            expected = self.state["archive_sha256"]
            if expected != archive_sha256(self.state["archive"]):
                raise ValueError("archive_sha256_mismatch")
            archive_path = self.run_dir / "archive.json"
            if archive_path.exists():
                try:
                    persisted = json.loads(archive_path.read_text(encoding="utf-8"))["entries"]
                    actual = archive_sha256(persisted)
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError("archive_sha256_mismatch") from exc
                if actual != expected:
                    raise ValueError("archive_sha256_mismatch")
        pending = self.state["pending_call"]
        if pending is not None and self.obp_dedup.adaptive_temperature:
            self._request_temperature(pending["purpose"], pending)
        self.ledger.reconcile_inflight()
        if pending is not None and pending["status"] == "inflight":
            used = self.ledger.snapshot()["total_used"]
            slot_index = pending["attempt"]
            attempt = None
            if slot_index is not None:
                attempt = self.ledger.get_attempt(slot_index)
            elif used > pending["before"]:
                latest = self.ledger.latest_attempt_after(pending["before"])
                if latest is not None:
                    slot_index, status, content = latest
                    attempt = (status, content)
            if attempt is not None:
                status, content = attempt
                if status == "response" and content is None:
                    # Ledgers written before response persistence cannot replay this reply.
                    status = "unknown"
                pending.update(attempt=slot_index, status=status, content=content)
            elif used == pending["before"]:
                # An adaptive request interrupted before reservation can reuse its saved temperature.
                if "temperature" not in pending:
                    self.state["pending_call"] = None
            else:
                raise ValueError("bilevel_pending_attempt_missing")
        if self.state["search_complete"]:
            self._reconcile_formal_budget()
        self._save()

    def _apply_pending(self):
        result = self.state["pending_call"]
        if result is None or result["status"] == "inflight":
            return
        purpose = result["purpose"]
        if purpose.startswith("outer_cold_start"):
            self._cold_result(result)
        elif purpose == "outer_stagnation_intervention":
            self._intervention_result(result)
        else:
            self._inner_result(result)

    def _reconcile_formal_budget(self):
        if not self._formal_budget_required:
            return
        charged = self.ledger.charged_attempts()
        total_used = len(charged)
        unsettled = sum(status in {"reserved", "sent"} for _, _, _, status in charged)
        artifacts_match = total_used == 60 and unsettled == 0 and self._formal_artifacts_match(charged)
        self.state["formal_budget_reconciled"] = artifacts_match
        if not self.state["formal_budget_reconciled"]:
            self.state["search_complete"] = False
            self._save()
            raise ValueError(f"formal_budget_reconciliation_failed: total_used={total_used}, "
                             f"unsettled={unsettled}, artifacts_match={artifacts_match}")

    def _formal_artifacts_match(self, charged):
        applied = [event for event in self.state["events"] if event["event"] == "request_applied"]
        history = self.state["history"]
        if self.state["pending_call"] is not None or not history or len(applied) != len(charged):
            return False
        if any(type(row.get("attempt")) is not int for row in (*applied, *history)):
            return False
        events = {row["attempt"]: row for row in applied}
        inner_history = {row["attempt"]: row for row in history}
        inner_slots = {slot for slot, kind, _, _ in charged if kind == "inner"}
        if (len(events) != len(applied) or len(inner_history) != len(history)
                or inner_history.keys() != inner_slots):
            return False
        inner_purposes = {}
        for slot, kind, purpose, transport in charged:
            event = events.get(slot, {})
            if (kind not in {"outer", "inner"} or not purpose.startswith(f"{kind}_")
                    or transport not in {"response", "failed", "unknown"}
                    or (event.get("purpose"), event.get("transport_status")) != (purpose, transport)):
                return False
            if kind == "inner":
                status = inner_history[slot].get("status")
                permitted = {"ok", "duplicate_source", *_REPAIR_STATUSES} if transport == "response" else {"provider_error"}
                if status not in permitted or event.get("result") != status:
                    return False
                inner_purposes[slot] = purpose

        switches = {(event.get("attempt"), event.get("config_id")) for event in self.state["events"]
                    if event["event"] == "config_switched"}
        proposals = {cfg["config_id"] for cfg in self.state["proposals"]}
        archived_inner = set()
        for entry in self.state["archive"]:
            meta = entry["generation_meta"]
            source, slot = meta.get("source"), meta.get("attempt")
            step = entry.get("eval_step")
            metrics = entry.get("dev_metrics")
            score = metrics.get("score") if isinstance(metrics, dict) else None
            if source == "successive_halving":
                if ("attempt" in meta or self.state.get("halving_complete") is not True
                        or type(step) is not int or step < 1 or not _finite_score(score)
                        or entry["solver_config"].get("config_id") not in proposals):
                    return False
                continue
            if type(slot) is not int:
                return False
            if source == "config_switch":
                if (events.get(slot, {}).get("purpose") != "outer_stagnation_intervention"
                        or (slot, entry["solver_config"]["config_id"]) not in switches):
                    return False
            else:
                history_row = inner_history.get(slot, {})
                history_score, history_step = history_row.get("score"), history_row.get("eval_step")
                if (slot not in inner_purposes or source != inner_purposes[slot] or slot in archived_inner
                        or history_row.get("status") != "ok"
                        or type(step) is not int or step < 1 or type(history_step) is not int or step != history_step
                        or not _finite_score(score) or not _finite_score(history_score) or score != history_score):
                    return False
                archived_inner.add(slot)
        return archived_inner == {slot for slot, row in inner_history.items() if row["status"] == "ok"}

    def run(self, resume):
        if resume:
            self._restore()
        else:
            self._save()
        if self.obp_dedup.enabled:
            _atomic_json(self.run_dir / "run_manifest.json", self.identity)
        if resume and self.state["search_complete"]:
            return self.state
        self._apply_pending()
        while not self.state["cold_start_complete"]:
            purpose = "outer_cold_start_retry" if self.state["cold_start_retry"] else "outer_cold_start"
            result = self._request(purpose, self._cold_prompt())
            if result is None:
                configs = repair_proposed_configs(self.task, [])
                self._event("outer_validation_repair", raw_count=0, repaired_count=len(configs))
                self.state["proposals"] = [cfg.to_dict() for cfg in configs]
                self.state["cold_start_complete"] = True
                self._save()
            else:
                self._cold_result(result)
        self._halving()
        while self.ledger.snapshot()["inner_remaining"] > 0:
            diagnostics = self._diagnostics()
            if self._intervention(diagnostics):
                continue
            recent = self.state["history"][-1:]
            repair = recent and recent[0]["status"] in _REPAIR_STATUSES
            result = self._request("inner_repair" if repair else "inner_evolve", self._inner_prompt(diagnostics))
            if result is None:
                break
            self._inner_result(result)
        self._snapshots()
        self._reconcile_formal_budget()
        self.state.update(search_complete=True, archive_sha256=archive_sha256(self.state["archive"]))
        self._save()
        return self.state


def run_bilevel_v3(
    task, run_dir, *, stage="stage1_separate_outer", run_id=None, seed=0,
    outer_cap=None, inner_cap=None, total_cap=None, dev_suite=None, eval_workers=1,
    mock=False, resume=False, api_key=None, release_dir=DEFAULT_KB_RELEASE_DIR,
    release_id=DEFAULT_KB_RELEASE_ID, manifest_sha256=DEFAULT_KB_MANIFEST_SHA256,
    eval_timeout_s=DEFAULT_EVAL_TIMEOUT_S,
    obp_skeleton_prompt=False, obp_diversity_parents=False, obp_adaptive_temperature=False,
    obp_dedup_all=False, allow_nonstandard_budget=False,
):
    """Run or resume a development-only search and return its checkpoint state."""
    task = normalize_problem_family(task)
    dedup = ObpDedupSwitches.for_task(
        task, skeleton_prompt=obp_skeleton_prompt, diversity_parents=obp_diversity_parents,
        adaptive_temperature=obp_adaptive_temperature, dedup_all=obp_dedup_all,
    )
    dedup.validate_budget(stage=stage, total_cap=total_cap, outer_cap=outer_cap, inner_cap=inner_cap, mock=mock,
                          allow_nonstandard_budget=allow_nonstandard_budget)
    if dedup.enabled and not mock and (release_id, manifest_sha256) != (DEFAULT_KB_RELEASE_ID, DEFAULT_KB_MANIFEST_SHA256):
        raise ValueError("paid_obp_dedup_requires_pinned_kb_release")
    release_dir = validate_public_input_path(release_dir)
    run_dir = guard_run_output_paths(run_dir)
    if type(eval_workers) is not int or eval_workers < 1:
        raise ValueError("eval_workers_must_be_positive")
    if type(seed) is not int or seed < 0:
        raise ValueError("seed_must_be_a_nonnegative_integer")
    if not mock and dev_suite is not None:
        raise ValueError("paid_run_requires_registered_dev_suite")
    if type(eval_timeout_s) not in (int, float) or not math.isfinite(eval_timeout_s) or eval_timeout_s <= 0:
        raise ValueError("eval_timeout_s_must_be_positive_and_finite")
    suite = load_dev_suite(task) if dev_suite is None else dev_suite
    if (not isinstance(suite, dict) or suite.get("split") not in {"dev", "dev_train"}
            or suite.get("role") not in {None, "diagnostic_interactive"}
            or suite.get("suite_role") not in {None, "diagnostic_interactive", "dev_search"}
            or not suite.get("instances")):
        raise ValueError("bilevel_search_requires_development_suite")
    run_id = run_dir.name if run_id is None else run_id
    dedup_metadata = dedup.metadata()
    identity = {
        "version": 1, "task": task, "run_id": run_id, "seed": seed, "mock": mock,
        "release_id": release_id, "manifest_sha256": manifest_sha256,
        "dev_suite_sha256": hashlib.sha256(_json(suite).encode("utf-8")).hexdigest(),
        **dedup_metadata,
    }
    arm_binding = ({"arm": dedup.arm_tag, "identity_sha256": archive_sha256(identity), **dedup_metadata}
                   if dedup.enabled else None)
    reply = model = None
    if not mock:
        from tools.run_quality_evolution import MODEL
        if api_key is None:
            load_local_env()
            api_key = os.environ.get("PARATERA_API_KEY")
        if not api_key:
            raise ValueError("PARATERA_API_KEY_missing")

        def reply(prompt, call_seed, usage, **options):
            return _live_reply(prompt, call_seed, api_key, usage, **options)

        model = MODEL
    with exclusive_file_lock(run_dir / "bilevel.lock", busy="bilevel_run_already_active"):
        ledger_path = run_dir / "budget.sqlite3"
        checkpoint = run_dir / "checkpoint_state.json"
        if resume and not ledger_path.is_file():
            raise FileNotFoundError("bilevel_resume_requires_checkpoint_and_ledger")
        if not resume and (checkpoint.exists() or ledger_path.exists()):
            raise ValueError("bilevel_run_exists_use_resume")
        restore = resume and checkpoint.is_file()
        if resume and dedup.enabled and not restore:
            raise FileNotFoundError("bilevel_resume_requires_checkpoint_and_ledger")
        if restore and json.loads(checkpoint.read_text(encoding="utf-8"))["identity"] != identity:
            raise ValueError("bilevel_checkpoint_identity_mismatch")
        ledger_options = dict(run_id=run_id, stage=stage, task=task, outer_cap=outer_cap,
                              inner_cap=inner_cap, total_cap=total_cap, arm_binding=arm_binding)
        if resume:
            ledger = BilevelBudgetLedger(ledger_path, **ledger_options)
        kb = KbAdapter(run_dir, release_dir=release_dir, release_id=release_id,
                       manifest_sha256=manifest_sha256)
        if not resume:
            ledger = BilevelBudgetLedger(ledger_path, **ledger_options)
        if resume and not restore and ledger.snapshot()["total_used"]:
            raise FileNotFoundError("bilevel_resume_requires_checkpoint_for_spent_budget")
        with DevEvaluationWorker(task, suite, eval_timeout_s, evaluate_dev) as worker:
            search = _Search(task, suite, run_dir, ledger, kb, identity, eval_workers, reply, model,
                             eval_worker=worker, obp_dedup=dedup)
            return search.run(restore)
