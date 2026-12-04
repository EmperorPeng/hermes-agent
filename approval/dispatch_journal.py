"""Durable dispatch ownership for calls with a stable Hermes tool identity."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from approval.dispatch_owner import dispatch_owner, dispatch_owner_exited
from approval.intent_journal import open_intent_journal, read_intent_journal
from hermes_cli.sqlite_util import add_column_if_missing, transaction

TERMINAL_APPROVAL_LANE = "terminal target"
KANBAN_UNRESOLVED_WRITE = "A tool write has an unknown outcome. Review the target before restarting this card."


def _schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tool_approvals (
            call_key TEXT PRIMARY KEY, challenge TEXT NOT NULL UNIQUE, meaning TEXT NOT NULL,
            status TEXT NOT NULL, expires_at REAL NOT NULL, updated_at REAL NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tool_approval_tasks (
            approval_key TEXT PRIMARY KEY, dispatch_key TEXT NOT NULL, tool TEXT NOT NULL,
            lane TEXT NOT NULL, task_key TEXT, board_task_key TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS tool_approval_tasks_runtime ON tool_approval_tasks(task_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS tool_approval_tasks_card ON tool_approval_tasks(board_task_key)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tool_dispatches (
            call_key TEXT PRIMARY KEY, receipt_id TEXT NOT NULL UNIQUE,
            tool_name TEXT NOT NULL, meaning TEXT NOT NULL, state TEXT NOT NULL
                CHECK (state IN ('dispatching', 'returned', 'outcome_unknown')),
            updated_at REAL NOT NULL, returned_at REAL, session_key TEXT, kanban_run_key TEXT, executor_owner TEXT
        )
    """)
    conn.execute("""CREATE INDEX IF NOT EXISTS tool_dispatches_pending
                     ON tool_dispatches(updated_at DESC) WHERE state != 'returned'""")
    columns = {column["name"] for column in conn.execute("PRAGMA table_info(tool_dispatches)")}
    if "session_key" not in columns:
        add_column_if_missing(conn, "tool_dispatches", "session_key", "session_key TEXT")
    if "kanban_run_key" not in columns:
        add_column_if_missing(conn, "tool_dispatches", "kanban_run_key", "kanban_run_key TEXT")
    if "executor_owner" not in columns:
        add_column_if_missing(conn, "tool_dispatches", "executor_owner", "executor_owner TEXT")
    conn.execute("""CREATE INDEX IF NOT EXISTS tool_dispatches_pending_session
                     ON tool_dispatches(session_key) WHERE state != 'returned'""")
    conn.execute("""CREATE INDEX IF NOT EXISTS tool_dispatches_pending_kanban
                     ON tool_dispatches(kanban_run_key) WHERE state != 'returned'""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tool_dispatch_exits (
            receipt_id TEXT PRIMARY KEY, observation_id TEXT NOT NULL UNIQUE,
            request_id TEXT NOT NULL UNIQUE, subject TEXT NOT NULL, observed_at REAL NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tool_dispatch_reviews (
            receipt_id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, subject TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK(outcome IN ('applied','no_effect')),
            evidence_ref TEXT NOT NULL, signed_request TEXT NOT NULL, reviewed_at REAL NOT NULL
        )
    """)


def tool_journal():
    return transaction(open_intent_journal(_schema), immediate=True)


def observe_dispatch_exit(root: Path, *, receipt_id: str, request_id: str, subject: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", receipt_id):
        raise ValueError("Invalid dispatch receipt")
    with transaction(open_intent_journal(_schema, root=root), immediate=True) as conn:
        prior = conn.execute("SELECT * FROM tool_dispatch_exits WHERE request_id=?", (request_id,)).fetchone()
        if prior:
            if (prior["receipt_id"], prior["subject"]) != (receipt_id, subject):
                raise DispatchRefusal("Exit observation request ID already used.", "control_conflict")
            return prior["observation_id"]
        existing = conn.execute("SELECT observation_id FROM tool_dispatch_exits WHERE receipt_id=?", (receipt_id,)).fetchone()
        if existing:
            raise DispatchRefusal("This receipt already has an exit observation.", "control_conflict")
        row = conn.execute("SELECT state, returned_at, executor_owner FROM tool_dispatches WHERE receipt_id=?",
                           (receipt_id,)).fetchone()
        if (not row or row["state"] not in ("dispatching", "outcome_unknown") or row["returned_at"] is not None
                or not dispatch_owner_exited(row["executor_owner"])):
            raise DispatchRefusal("Executor exit could not be established.", "control_conflict")
        observation_id = uuid.uuid4().hex
        now = time.time()
        conn.execute("""INSERT INTO tool_dispatch_exits
                     (receipt_id, observation_id, request_id, subject, observed_at) VALUES (?, ?, ?, ?, ?)""",
                     (receipt_id, observation_id, request_id, subject, now))
        conn.execute("UPDATE tool_dispatches SET state='outcome_unknown', updated_at=? WHERE receipt_id=?",
                     (now, receipt_id))
        return observation_id


def reconcile_tool_dispatch(root: Path, *, receipt_id: str, request_id: str, subject: str,
                            outcome: str, evidence_ref: str, signed_request: dict,
                            exit_observation_id: str | None = None) -> bool:
    """Record one signed observation against a finished local invocation, preserving its call-ID fence."""
    if (outcome not in ("applied", "no_effect") or not re.fullmatch(r"[0-9a-f]{32}", receipt_id)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", evidence_ref)):
        raise ValueError("Invalid dispatch review")
    with transaction(open_intent_journal(_schema, root=root), immediate=True) as conn:
        envelope = encode(signed_request)
        review = conn.execute(
            "SELECT subject, signed_request FROM tool_dispatch_reviews "
            "WHERE request_id=? OR receipt_id=?", (request_id, receipt_id),
        ).fetchall()
        if review:
            if len(review) == 1 and tuple(review[0]) == (subject, envelope):
                return True
            raise DispatchRefusal("A different review already exists.", "control_conflict")
        dispatch = conn.execute(
            "SELECT state, returned_at FROM tool_dispatches WHERE receipt_id=?", (receipt_id,)
        ).fetchone()
        if dispatch is None or dispatch["state"] != "outcome_unknown":
            raise DispatchRefusal("The local invocation has no settled, reviewable hold.", "control_conflict")
        if dispatch["returned_at"] is None or exit_observation_id is not None:
            if not conn.execute("SELECT 1 FROM tool_dispatch_exits WHERE receipt_id=? AND observation_id=?",
                                (receipt_id, exit_observation_id)).fetchone():
                raise DispatchRefusal("The review requires the matching executor exit observation.", "control_conflict")
        now = time.time()
        conn.execute(
            """INSERT INTO tool_dispatch_reviews
               (receipt_id, request_id, subject, outcome, evidence_ref, signed_request, reviewed_at)
               VALUES (?,?,?,?,?,?,?)""", (receipt_id, request_id, subject, outcome, evidence_ref, envelope, now),
        )
        if outcome == "no_effect":
            conn.execute("UPDATE tool_dispatches SET state='returned', updated_at=? WHERE receipt_id=?", (now, receipt_id))
        return False


def encode(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _session_key(profile: str, session: str) -> str:
    return digest(encode([profile, session]))


def _kanban_run_key(board: Path, task: str, run: str, lock: str) -> str:
    return digest(encode([os.path.normcase(str(board.resolve())), task, run, lock]))


@dataclass(frozen=True)
class _KanbanRun:
    board: Path
    task: str
    run: str
    lock: str

    @classmethod
    def current(cls, name: str) -> _KanbanRun | None:
        from tools.results import tool_may_have_side_effect

        board = os.environ.get("HERMES_KANBAN_DB", "").strip()
        task = os.environ.get("HERMES_KANBAN_TASK", "").strip()
        run = os.environ.get("HERMES_KANBAN_RUN_ID", "").strip()
        lock = os.environ.get("HERMES_KANBAN_CLAIM_LOCK", "").strip()
        if board and task and run.isdecimal() and lock and tool_may_have_side_effect(name):
            return cls(Path(board), task, run, lock)
        return None

    def key(self) -> str:
        return _kanban_run_key(self.board, self.task, self.run, self.lock)

    def require_live(self) -> None:
        from agent.kanban_turn_recovery import worker_claim_is_live

        if not worker_claim_is_live(
            task_id=self.task, db_path=str(self.board), run_id=self.run, claim_lock=self.lock, verify_pid=False,
        ):
            raise DispatchRefusal("The Kanban attempt no longer owns this write.", "dispatch_cancelled")


def tool_payload(name: str, args: dict) -> str:
    from tools.arg_coercion import coerce_tool_args

    copied = json.loads(encode(args))
    return encode({"tool": name, "arguments": coerce_tool_args(name, copied)})


@dataclass(frozen=True)
class ToolCallIdentity:
    profile: str
    session: str
    turn: str
    call: str
    task: str

    @classmethod
    def from_ids(cls, *, session_id=None, turn_id=None, tool_call_id=None, task_id=None):
        from approval.context import get_current_session_key
        from hermes_constants import get_hermes_home
        from terminal_backends.hosted_scope import hosted_scope

        if hosted_scope() is not None:
            return None
        session = session_id or get_current_session_key(default="")
        if all(isinstance(value, str) and value for value in (session, turn_id, tool_call_id)):
            return cls(str(get_hermes_home().resolve()), session, turn_id, tool_call_id, task_id or "")
        return None

    def key(self, lane: str = "") -> str:
        parts = [self.profile, self.session, self.turn, self.call]
        if lane:
            parts.append(lane)
        return digest(encode(parts))


class DispatchRefusal(RuntimeError):
    def __init__(self, message: str, status: str, *, receipt_id: str | None = None):
        super().__init__(message)
        self.status = status
        self.receipt_id = receipt_id

    def as_tool_result(self) -> str:
        from tools.registry import tool_error

        extra = {"status": self.status}
        if self.receipt_id:
            extra["dispatch_receipt_id"] = self.receipt_id
        return tool_error(str(self), **extra)


@dataclass
class _Dispatch:
    identity: ToolCallIdentity
    tool_name: str
    meaning: str
    receipt_id: str
    _delegated: bool = False
    _uncertain: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def use_delegation(self, name: str, meaning: str) -> None:
        with self._lock:
            if self._delegated or name != self.tool_name or meaning != self.meaning:
                raise DispatchRefusal("The delegated tool call changed or already ran.", "dispatch_conflict",
                                      receipt_id=self.receipt_id)
            self._delegated = True

    def complete(self, state: str) -> None:
        with self._lock:
            if self._uncertain:
                state = "outcome_unknown"
        with tool_journal() as conn:
            now = time.time()
            row = conn.execute(
                """UPDATE tool_dispatches
                   SET state=CASE WHEN state='outcome_unknown' THEN state ELSE ? END,
                       updated_at=?, returned_at=?
                   WHERE call_key=? AND receipt_id=? AND returned_at IS NULL
                     AND NOT EXISTS (SELECT 1 FROM tool_dispatch_exits e WHERE e.receipt_id=tool_dispatches.receipt_id)""",
                (state, now, now, self.identity.key(), self.receipt_id),
            )
            if row.rowcount != 1:
                raise DispatchRefusal("The dispatch receipt could not be recorded.", "outcome_unknown",
                                      receipt_id=self.receipt_id)

    def note_uncertain_result(self) -> None:
        with self._lock:
            self._uncertain = True


_current: ContextVar[_Dispatch | None] = ContextVar("adele_tool_dispatch", default=None)


def current_tool_identity(name: str) -> ToolCallIdentity | None:
    dispatch = _current.get()
    return dispatch.identity if dispatch is not None and dispatch.tool_name == name else None


def current_tool_receipt(name: str, profile: Path):
    dispatch = _current.get()
    if dispatch and dispatch.tool_name == name and dispatch.identity.profile == str(profile.resolve()):
        return dispatch.receipt_id, dispatch.identity
    return None


def has_enclosing_dispatch(identity: ToolCallIdentity | None, name: str) -> bool:
    current = _current.get()
    return current is not None and current.identity == identity and current.tool_name == name


def check_approval_can_start(conn, identity: ToolCallIdentity, lane: str) -> None:
    row = conn.execute(
        "SELECT receipt_id, state FROM tool_dispatches WHERE call_key=?", (identity.key(),)
    ).fetchone()
    if row is None:
        return
    current = _current.get()
    # Terminal detection runs inside the generic dispatch, after resolving cwd.
    if (lane == TERMINAL_APPROVAL_LANE and current is not None and current.identity == identity
            and current.tool_name == "terminal" and row["receipt_id"] == current.receipt_id
            and row["state"] == "dispatching"):
        return
    raise DispatchRefusal("This tool call already has a dispatch receipt.", "duplicate_dispatch",
                          receipt_id=row["receipt_id"])


def _claim(identity: ToolCallIdentity, name: str, meaning: str, approval, kanban_run_key: str | None) -> _Dispatch:
    call_key = identity.key()
    with tool_journal() as conn:
        previous = conn.execute(
            "SELECT receipt_id, meaning, state FROM tool_dispatches WHERE call_key=?", (call_key,)
        ).fetchone()
        if previous is not None:
            receipt_id = previous["receipt_id"]
            if meaning != previous["meaning"]:
                raise DispatchRefusal("This call ID is already bound to a different tool or input.",
                                      "dispatch_conflict", receipt_id=receipt_id)
            review = conn.execute("SELECT outcome FROM tool_dispatch_reviews WHERE receipt_id=?", (receipt_id,)).fetchone()
            if review:
                raise DispatchRefusal(f"The operator recorded this call's outcome as {review['outcome']}.",
                                      "duplicate_dispatch", receipt_id=receipt_id)
            if previous["state"] != "returned":
                raise DispatchRefusal("This call may already have taken effect. Check its target before retrying.",
                                      "outcome_unknown", receipt_id=receipt_id)
            raise DispatchRefusal("This call already returned a result. The original result belongs to its turn.",
                                  "duplicate_dispatch", receipt_id=receipt_id)

        # Honor pre-existing approval rows too, including a terminal-specific
        # grant from an older runtime. A policy change cannot detach these holds.
        rows = conn.execute(
            "SELECT call_key, challenge, status FROM tool_approvals WHERE call_key IN (?, ?)",
            (call_key, identity.key(TERMINAL_APPROVAL_LANE)),
        )
        for row in rows:
            if (row["call_key"], row["challenge"]) == approval and row["status"] == "approved":
                continue
            if row["status"] == "dispatching":
                raise DispatchRefusal("A previous approval may already have taken effect. Check the target.",
                                      "outcome_unknown")
            raise DispatchRefusal("This call already has a separate approval record.", "duplicate_dispatch")

        receipt_id = uuid.uuid4().hex
        conn.execute(
            """INSERT INTO tool_dispatches
               (call_key, receipt_id, tool_name, meaning, state, updated_at, session_key, kanban_run_key, executor_owner)
               VALUES (?, ?, ?, ?, 'dispatching', ?, ?, ?, ?)""",
            (call_key, receipt_id, name[:128], meaning, time.time(),
             _session_key(identity.profile, identity.session), kanban_run_key, dispatch_owner()),
        )
    return _Dispatch(identity, name, meaning, receipt_id)


def dispatch_outcome_unknown(result) -> bool:
    if isinstance(result, str) and '"outcome_unknown"' not in result:
        return False
    try:
        body = json.loads(result) if isinstance(result, str) else result
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("status") == "outcome_unknown"


def mark_dispatch_unobserved(identity: ToolCallIdentity | None) -> None:
    """Keep the hold when the turn abandons a tool after dispatch may have started."""
    if identity is None:
        return
    with tool_journal() as conn:
        conn.execute(
            """UPDATE tool_dispatches SET state='outcome_unknown', updated_at=?
               WHERE call_key=? AND state='dispatching'""",
            (time.time(), identity.key()),
        )


def run_dispatch(identity: ToolCallIdentity | None, name: str, args: dict, execute, *,
                 approval=None, delegated: bool = False):
    from terminal_backends.hosted_scope import hosted_scope
    from tools.context import is_interrupted

    if identity is None or hosted_scope() is not None:
        return execute(args)
    if is_interrupted():
        raise DispatchRefusal("The tool call was stopped before dispatch.", "dispatch_cancelled")
    try:
        # Hold our own copy through the handler handoff. A mutable middleware
        # argument object must not alter a call after the receipt is committed.
        owned_args = json.loads(json.dumps(args, ensure_ascii=True, allow_nan=False))
        meaning = digest(encode([identity.task, tool_payload(name, owned_args)]))
        use_existing = delegated and has_enclosing_dispatch(identity, name)
        kanban_run = _KanbanRun.current(name)
        if use_existing:
            current = _current.get()
            current.use_delegation(name, meaning)
        else:
            claim = _claim(identity, name, meaning, approval, kanban_run.key() if kanban_run else None)
    except DispatchRefusal:
        raise
    except (TypeError, ValueError) as exc:
        raise DispatchRefusal("The tool input cannot be recorded for dispatch.", "dispatch_conflict") from exc
    except (OSError, sqlite3.Error) as exc:
        raise DispatchRefusal("The tool dispatch journal is unavailable.", "dispatch_unavailable") from exc

    if use_existing:
        if is_interrupted():
            raise DispatchRefusal("The tool call was stopped before dispatch.", "dispatch_cancelled")
        result = execute(owned_args)
        if dispatch_outcome_unknown(result):
            current.note_uncertain_result()
        return result
    if is_interrupted():
        claim.complete("returned")
        raise DispatchRefusal("The tool call was stopped before dispatch.", "dispatch_cancelled",
                              receipt_id=claim.receipt_id)
    if kanban_run is not None:
        try:
            kanban_run.require_live()
        except DispatchRefusal:
            claim.complete("returned")
            raise
    token = _current.set(claim)
    try:
        result = execute(owned_args)
    except Exception:
        # The handler has unwound. Its external effects still need evidence.
        try:
            claim.complete("outcome_unknown")
        except (OSError, sqlite3.Error):
            pass  # The original dispatch claim remains held.
        raise
    finally:
        _current.reset(token)
    try:
        claim.complete("outcome_unknown" if dispatch_outcome_unknown(result) else "returned")
    except (OSError, sqlite3.Error) as exc:
        raise DispatchRefusal("The tool returned before its receipt could be recorded. Check the target.",
                              "outcome_unknown", receipt_id=claim.receipt_id) from exc
    return result


def read_pending_tool_dispatches(root: Path) -> dict:
    """Return a bounded fleet view without creating a journal or opening tool outputs."""
    empty = {"state": "available", "count": 0, "pending": [], "recent_reviews": []}
    try:
        conn = read_intent_journal(root)
        if conn is None:
            return empty
        with closing(conn):
            conn.execute("BEGIN")
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tool_dispatches'"
            ).fetchone():
                return empty
            count = conn.execute("SELECT COUNT(*) FROM tool_dispatches WHERE state != 'returned'").fetchone()[0]
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tool_dispatch_exits'").fetchone():
                rows = conn.execute(
                    """SELECT d.receipt_id, d.tool_name, d.state, d.updated_at, d.returned_at,
                              e.observation_id AS exit_observation_id, e.observed_at AS exit_observed_at
                       FROM tool_dispatches d LEFT JOIN tool_dispatch_exits e ON e.receipt_id=d.receipt_id
                       WHERE d.state != 'returned' ORDER BY d.updated_at DESC LIMIT 32"""
                )
            else:
                rows = conn.execute(
                    """SELECT receipt_id, tool_name, state, updated_at, returned_at FROM tool_dispatches
                       WHERE state != 'returned' ORDER BY updated_at DESC LIMIT 32"""
                )
            reviews = []
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tool_dispatch_reviews'").fetchone():
                reviews = [dict(row) for row in conn.execute(
                    """SELECT receipt_id, request_id, subject, outcome, evidence_ref, reviewed_at
                       FROM tool_dispatch_reviews ORDER BY reviewed_at DESC LIMIT 32"""
                )]
            return {"state": "available", "count": count, "pending": [dict(row) for row in rows],
                    "recent_reviews": reviews}
    except (OSError, sqlite3.Error):
        return {"state": "unavailable"}


def session_pending_write(root: Path, profile: Path, *session_ids: str) -> str | None:
    """Find an unobserved side-effecting dispatch in a bound conversation. Storage errors propagate."""
    from tools.results import tool_may_have_side_effect

    conn = read_intent_journal(root)
    if conn is None:
        return None
    with closing(conn):
        if not any(column["name"] == "session_key" for column in conn.execute("PRAGMA table_info(tool_dispatches)")):
            return None
        profile_key = str(profile.resolve())
        for session_id in dict.fromkeys(session_ids):
            rows = conn.execute(
                """SELECT tool_name FROM tool_dispatches
                   WHERE session_key=? AND state != 'returned' ORDER BY updated_at DESC""",
                (_session_key(profile_key, session_id),),
            )
            for row in rows:
                if tool_may_have_side_effect(row["tool_name"]):
                    return row["tool_name"]
    return None


def kanban_pending_write(root: Path, board: Path, task: str, run: str, lock: str) -> bool:
    """Whether this exact Kanban attempt retained a side-effecting dispatch without settlement."""
    conn = read_intent_journal(root)
    if conn is None:
        return False
    with closing(conn):
        if not any(column["name"] == "kanban_run_key" for column in conn.execute("PRAGMA table_info(tool_dispatches)")):
            return False
        return conn.execute(
            """SELECT 1 FROM tool_dispatches
               WHERE kanban_run_key=? AND state != 'returned' LIMIT 1""",
            (_kanban_run_key(board, task, run, lock),),
        ).fetchone() is not None
