"""Persistent accounting for the physical attempts of one bilevel run."""

from __future__ import annotations

import json
from shutil import copyfile
import sqlite3
from tempfile import TemporaryDirectory
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from agent_skill_loop.request_budget import RequestSlot, _compute_response_sha256, _utc_now

STAGE1 = "stage1_separate_outer"
STAGE2 = "stage2_equal_total"
_TASK_CAPS = {"cvrp": 100, "tsp": 60, "obp": 60, "online_bin_packing": 60}
_TERMINAL_STATES = {"response", "failed", "cancelled", "unknown", "ok"}


class BilevelBudgetLedger:
    """Reserve outer and inner attempts against one WAL database.

    The owner calls ``reconcile_inflight`` once on resume, after the prior
    writer has stopped. Unknown attempts remain charged permanently.
    """

    def __init__(self, path, *, run_id, stage, outer_cap=None, inner_cap=None,
                 total_cap=None, task=None, arm_binding=None):
        if stage not in {STAGE1, STAGE2}:
            raise ValueError(f"unknown bilevel budget stage: {stage!r}")
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("run_id must be a nonempty string")
        task_cap = _TASK_CAPS.get(task)
        outer_ceiling = 5 if stage == STAGE1 else 3
        if outer_cap is None:
            outer_cap = outer_ceiling
        if inner_cap is None:
            inner_cap = total_cap if stage == STAGE2 and total_cap is not None else task_cap
        if type(inner_cap) is not int or inner_cap < 0:
            raise ValueError("inner_cap must be a nonnegative integer or defaultable from task")
        if type(outer_cap) is not int or outer_cap < 0:
            raise ValueError("outer_cap must be a nonnegative integer")
        if outer_cap > outer_ceiling:
            raise ValueError(f"outer_cap exceeds protocol ceiling of {outer_ceiling}")
        if total_cap is None:
            if stage == STAGE1:
                total_cap = outer_cap + inner_cap
            else:
                total_cap = task_cap if task_cap is not None else inner_cap
        if type(total_cap) is not int or total_cap < 0:
            raise ValueError("total_cap must be a nonnegative integer")
        if stage == STAGE1 and total_cap != outer_cap + inner_cap:
            raise ValueError("stage1 total_cap must equal outer_cap + inner_cap")
        if stage == STAGE2 and max(outer_cap, inner_cap) > total_cap:
            raise ValueError("stage2 outer_cap and inner_cap must each be at most total_cap")

        self.path = Path(path).resolve()
        self.run_id, self.stage = run_id, stage
        self.outer_cap, self.inner_cap, self.total_cap = outer_cap, inner_cap, total_cap
        expected = (run_id, stage, outer_cap, inner_cap, total_cap)
        binding = None if arm_binding is None else json.dumps(arm_binding, sort_keys=True)
        # Historical all-off runs can resume an empty file left before SQLite initialized it.
        if self.path.exists() and (binding is not None or self.path.stat().st_size != 0):
            try:
                with self._readonly_metadata_connection() as conn:
                    self._check_metadata(conn, expected, binding)
            except sqlite3.DatabaseError as exc:
                raise ValueError("bilevel budget metadata unreadable") from exc
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode != "wal":
                raise RuntimeError(f"unable to enable WAL on budget ledger: {mode}")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS metadata (
                        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                        run_id TEXT NOT NULL, stage TEXT NOT NULL, outer_cap INTEGER NOT NULL,
                        inner_cap INTEGER NOT NULL, total_cap INTEGER NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS attempts (
                        slot_index INTEGER PRIMARY KEY AUTOINCREMENT,
                        request_id TEXT NOT NULL UNIQUE, purpose TEXT NOT NULL,
                        kind TEXT NOT NULL, problem TEXT NOT NULL, attempt INTEGER, model TEXT,
                        state TEXT NOT NULL, reserved_at TEXT NOT NULL,
                        sent_at TEXT, finished_at TEXT, details TEXT, content TEXT
                    )
                """)
                if "content" not in {column[1] for column in conn.execute("PRAGMA table_info(attempts)")}:
                    conn.execute("ALTER TABLE attempts ADD COLUMN content TEXT")
                actual = conn.execute("""
                    SELECT run_id, stage, outer_cap, inner_cap, total_cap
                    FROM metadata WHERE singleton = 1
                """).fetchone()
                if actual is None:
                    conn.execute("INSERT INTO metadata VALUES (1, ?, ?, ?, ?, ?)", expected)
                    if binding is not None:
                        conn.execute("""
                            CREATE TABLE obp_dedup_metadata (
                                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                                binding TEXT NOT NULL
                            )
                        """)
                        conn.execute("INSERT INTO obp_dedup_metadata VALUES (1, ?)", (binding,))
                elif actual != expected:
                    raise ValueError(f"bilevel budget metadata mismatch: expected {expected!r}, found {actual!r}")
                else:
                    self._check_metadata(conn, expected, binding)

    @contextmanager
    def _readonly_metadata_connection(self):
        wal = self.path.with_name(self.path.name + "-wal")
        if not wal.exists() or wal.stat().st_size == 0:
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
                yield conn
            return
        # The caller holds the run lock. Read the crash WAL from a private copy so
        # SQLite can rebuild its shared-memory index without touching the source ledger.
        with TemporaryDirectory(prefix="bilevel-ledger-") as directory:
            snapshot = Path(directory) / self.path.name
            copyfile(self.path, snapshot)
            copyfile(wal, snapshot.with_name(wal.name))
            with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)) as conn:
                yield conn

    @staticmethod
    def _check_metadata(conn, expected, binding):
        actual = conn.execute("""
            SELECT run_id, stage, outer_cap, inner_cap, total_cap FROM metadata WHERE singleton = 1
        """).fetchone()
        if actual != expected:
            raise ValueError(f"bilevel budget metadata mismatch: expected {expected!r}, found {actual!r}")
        tagged = conn.execute("""
            SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'obp_dedup_metadata'
        """).fetchone()
        actual_binding = conn.execute(
            "SELECT binding FROM obp_dedup_metadata WHERE singleton = 1"
        ).fetchone() if tagged else None
        if (tagged is not None) != (binding is not None) or (
            binding is not None and actual_binding != (binding,)
        ):
            raise ValueError("bilevel budget arm or run identity metadata mismatch")

    def _connect(self):
        return sqlite3.connect(self.path, timeout=30.0)

    @contextmanager
    def _transaction(self):
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    @staticmethod
    def _kind(purpose):
        if isinstance(purpose, str):
            prefix, separator, suffix = purpose.partition("_")
            if separator and suffix and prefix in {"outer", "inner"}:
                return prefix
        raise ValueError(f"unknown bilevel budget purpose: {purpose!r}")

    def _snapshot(self, conn):
        counts = dict(conn.execute("""
            SELECT kind, COUNT(*) FROM attempts WHERE state != 'cancelled' GROUP BY kind
        """))
        outer_used, inner_used = counts.get("outer", 0), counts.get("inner", 0)
        total_used = outer_used + inner_used
        outer_remaining = max(0, self.outer_cap - outer_used)
        inner_remaining = max(0, self.inner_cap - inner_used)
        if self.stage == STAGE1:
            total_remaining = outer_remaining + inner_remaining
        else:
            total_remaining = max(0, self.total_cap - total_used)
            outer_remaining = min(outer_remaining, total_remaining)
            inner_remaining = min(inner_remaining, total_remaining)
        return {
            "stage": self.stage, "outer_used": outer_used, "inner_used": inner_used,
            "total_used": total_used, "outer_cap": self.outer_cap, "inner_cap": self.inner_cap,
            "total_cap": self.total_cap, "outer_remaining": outer_remaining,
            "inner_remaining": inner_remaining, "total_remaining": total_remaining,
        }

    def snapshot(self):
        with closing(self._connect()) as conn:
            return self._snapshot(conn)

    def charged_attempts(self):
        with closing(self._connect()) as conn:
            return conn.execute("""
                SELECT slot_index, kind, purpose, state FROM attempts
                WHERE state != 'cancelled' ORDER BY slot_index
            """).fetchall()

    def attempts_used(self, purpose):
        self._kind(purpose)
        with closing(self._connect()) as conn:
            return conn.execute("""
                SELECT COUNT(*) FROM attempts WHERE purpose = ? AND state != 'cancelled'
            """, (purpose,)).fetchone()[0]

    def reserve(self, *, purpose, problem="", attempt=None, model=None):
        kind = self._kind(purpose)
        with self._transaction() as conn:
            if not self._snapshot(conn)[f"{kind}_remaining"]:
                return None
            request_id = uuid.uuid4().hex
            cursor = conn.execute("""
                INSERT INTO attempts (request_id, purpose, kind, problem, attempt, model, state, reserved_at)
                VALUES (?, ?, ?, ?, ?, ?, 'reserved', ?)
            """, (request_id, purpose, kind, problem, attempt, model, _utc_now()))
            return RequestSlot(cursor.lastrowid, purpose, problem, attempt, model, request_id=request_id)

    def mark_sent(self, slot):
        sent_at = _utc_now()
        with self._transaction() as conn:
            cursor = conn.execute("""
                UPDATE attempts SET state = 'sent', sent_at = ?
                WHERE slot_index = ? AND request_id = ? AND state = 'reserved'
            """, (sent_at, slot.index, slot.request_id))
            if cursor.rowcount != 1:
                raise ValueError("reservation is not pending")
        slot.state = "sent"
        slot.sent_at_utc = sent_at

    def commit(self, slot, state="ok", **fields):
        if state not in _TERMINAL_STATES:
            raise ValueError(f"unknown terminal budget state: {state!r}")
        details = {name: fields[name] for name in (
            "elapsed_seconds", "status", "error_code", "input_tokens", "output_tokens",
            "cached_tokens", "provider_request_id", "served_model",
        ) if name in fields}
        digest = _compute_response_sha256(fields)
        if digest is not None:
            details["response_sha256"] = digest
        with self._transaction() as conn:
            cursor = conn.execute("""
                UPDATE attempts SET state = ?, finished_at = ?, details = ?, content = ?
                WHERE slot_index = ? AND request_id = ?
                  AND (state = 'reserved' OR (state = 'sent' AND ? != 'cancelled'))
            """, (state, _utc_now(), json.dumps(details, sort_keys=True), fields.get("response_text"),
                  slot.index, slot.request_id, state))
            if cursor.rowcount != 1:
                raise ValueError("reservation is no longer inflight or cannot be cancelled")
        slot.state = state
        for name, value in details.items():
            setattr(slot, name, value)

    def finish(self, slot, state, **fields):
        self.commit(slot, state, **fields)

    def get_attempt(self, slot_index):
        with closing(self._connect()) as conn:
            return conn.execute(
                "SELECT state, content FROM attempts WHERE slot_index = ?", (slot_index,),
            ).fetchone()

    def latest_attempt_after(self, slot_index):
        with closing(self._connect()) as conn:
            return conn.execute("""
                SELECT slot_index, state, content FROM attempts
                WHERE slot_index > ? AND state != 'cancelled' ORDER BY slot_index DESC LIMIT 1
            """, (slot_index,)).fetchone()

    def reconcile_inflight(self):
        with self._transaction() as conn:
            cursor = conn.execute("""
                UPDATE attempts SET state = 'unknown', finished_at = ?
                WHERE state IN ('reserved', 'sent')
            """, (_utc_now(),))
            return cursor.rowcount
