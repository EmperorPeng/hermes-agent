"""Operator cancellation of a single bound Kanban worker turn."""

import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from hermes_cli.kanban_operator_review import fleet_board_path, review_digest


class CancelConflict(ValueError):
    pass


def return_manual_work(conn, *, board, tenant, task_id, request_id, summary):
    """Return an operator's correction to an acknowledged, cancelled worker's card."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_context import _CTX_MAX_COMMENT_BYTES

    if not isinstance(summary, str) or not 1 <= len(summary.strip()) <= _CTX_MAX_COMMENT_BYTES:
        raise ValueError(f"Describe the work you changed in 1 to {_CTX_MAX_COMMENT_BYTES} characters")
    summary = summary.strip()
    with kb.write_txn(conn):
        card = conn.execute("SELECT status,assignee,current_run_id,claim_lock,block_kind FROM tasks "
                            "WHERE id=? AND COALESCE(tenant,'')=?", (task_id, tenant or "")).fetchone()
        cancel = conn.execute("SELECT run_id,returned_at FROM adele_run_cancellations "
                              "WHERE board=? AND task_id=? AND request_id=?",
                              (board, task_id, request_id)).fetchone() if card and _has_ledger(conn) else None
        if not cancel or cancel["returned_at"] is None:
            raise CancelConflict("No returned worker turn for that card and cancellation request")
        run_id = cancel["run_id"]
        digest = review_digest([task_id, request_id, summary])
        previous = kb._latest_event(conn, task_id, "operator_work_returned", run_id)
        if previous:
            saved = json.loads(previous["payload"])
            if saved["digest"] != digest:
                raise CancelConflict("This handback was already recorded with different corrections")
            return {**saved, "task_id": task_id, "replayed": True, "current_status": card["status"]}
        block = kb._latest_event(conn, task_id, "blocked")
        latest_run = conn.execute("SELECT MAX(id) FROM task_runs WHERE task_id=?", (task_id,)).fetchone()[0]
        if (card["status"] != "blocked" or card["block_kind"] != "needs_input" or card["current_run_id"] is not None
                or card["claim_lock"] or latest_run != run_id or not block
                or json.loads(block["payload"] or "{}").get("request_id") != request_id):
            raise CancelConflict("The card has moved since this cancellation. Review its current run and status")
        if not card["assignee"]:
            raise CancelConflict("Assign the card to the profile that should continue the work")
        comment_id = kb.add_comment(conn, task_id, "operator", summary)
        if not kb.unblock_task(conn, task_id):
            raise CancelConflict("Unable to resume the selected card")
        status = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()[0]
        saved = {"digest": digest, "request_id": request_id, "cancelled_run_id": run_id, "comment_id": comment_id,
                 "assignee": card["assignee"], "status_after_handback": status}
        kb._append_event(conn, task_id, "operator_work_returned", saved, run_id=run_id)
        return {**saved, "task_id": task_id, "replayed": False, "current_status": status}


def permitted(policy, decision):
    entry = policy["keys"][decision["key_id"]]
    targets = entry.get("kanban_cancel_targets")
    cards = targets.get(decision["board"]) if isinstance(targets, dict) else None
    runs = cards.get(decision["task_id"]) if isinstance(cards, dict) else None
    return isinstance(runs, list) and decision["run_id"] in runs


def _has_ledger(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='adele_run_cancellations'").fetchone()


def receipt(conn, params):
    if not _has_ledger(conn):
        return None
    row = conn.execute(
        "SELECT request_id, digest, accepted_at, returned_at FROM adele_run_cancellations "
        "WHERE request_id=? AND fleet_id=? AND key_id=? AND board=? AND task_id=? AND run_id=?",
        tuple(params[k] for k in ("request_id", "fleet_id", "key_id", "board", "task_id", "run_id")),
    ).fetchone()
    if row:
        return {"request_id": row[0], "decision_sha256": row[1], "accepted_at": row[2],
                "worker_turn_returned_at": row[3]}
    return None


def _bound_claim(conn, task_id, run_id):
    now = int(time.time())
    row = conn.execute(
        "SELECT t.claim_lock, e.id, e.payload FROM tasks t JOIN task_runs r "
        "ON r.id=t.current_run_id AND r.task_id=t.id AND r.claim_lock=t.claim_lock "
        "JOIN task_events e ON e.run_id=r.id AND e.task_id=t.id AND e.kind='worker_bound' "
        "WHERE t.id=? AND r.id=? AND t.status='running' AND r.status='running' AND r.ended_at IS NULL "
        "AND t.claim_expires>=? AND r.claim_expires>=? "
        "AND NOT EXISTS (SELECT 1 FROM task_events WHERE task_id=t.id AND run_id=r.id AND kind='worker_result') "
        "ORDER BY e.id DESC LIMIT 1", (task_id, run_id, now, now),
    ).fetchone()
    if row:
        binding = json.loads(row[2])
        if (isinstance(binding, dict) and binding.get("cooperative_cancel") is True
                and binding.get("claim_lock") == row[0] and type(binding.get("pid")) is int and binding["pid"] > 0):
            return row[0], row[1], binding["pid"]
    return None


def submit(root, decision):
    from hermes_cli import kanban_db as kb

    board, task_id, run_id = decision["board"], decision["task_id"], int(decision["run_id"])
    path = fleet_board_path(root, board)
    digest = review_digest(decision)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as conn, kb.write_txn(conn):
        conn.execute("""CREATE TABLE IF NOT EXISTS adele_run_cancellations (
            request_id TEXT PRIMARY KEY, fleet_id TEXT NOT NULL, key_id TEXT NOT NULL,
            board TEXT NOT NULL, task_id TEXT NOT NULL, run_id INTEGER NOT NULL,
            binding_id INTEGER NOT NULL, decision TEXT NOT NULL, digest TEXT NOT NULL,
            accepted_at INTEGER NOT NULL, returned_at INTEGER, UNIQUE(task_id,run_id))""")
        previous = receipt(conn, decision)
        if previous and previous["decision_sha256"] == digest:
            return previous, True
        bound = _bound_claim(conn, task_id, run_id)
        if not bound:
            raise CancelConflict("No matching active worker")
        try:
            conn.execute("INSERT INTO adele_run_cancellations "
                         "(request_id,fleet_id,key_id,board,task_id,run_id,binding_id,decision,digest,accepted_at) "
                         "VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (decision["request_id"], decision["fleet_id"], decision["key_id"], board, task_id,
                          run_id, bound[1], json.dumps(decision), digest, int(time.time())))
        except sqlite3.IntegrityError as exc:
            raise CancelConflict("Request or run already reserved") from exc
        return receipt(conn, decision), False


def pending_for_worker(conn, context):
    """Only a signature for this still-current binding can interrupt its private agent."""
    from gateway.adele_stop_control import RUN_CANCEL_VERB, _authorize
    from hermes_cli.adele_control import valid_cancel_target
    from hermes_constants import get_default_hermes_root

    if not _has_ledger(conn):
        return None
    row = conn.execute("SELECT decision, binding_id, digest, request_id, fleet_id, key_id FROM adele_run_cancellations "
                       "WHERE task_id=? AND run_id=? AND returned_at IS NULL",
                       (context["task_id"], context["run_id"])).fetchone()
    if not row:
        return None
    bound = _bound_claim(conn, context["task_id"], context["run_id"])
    if bound != (context["claim_lock"], row[1], os.getpid()):
        return None
    decision = json.loads(row[0])
    root = get_default_hermes_root().resolve()
    if (not valid_cancel_target(decision) or decision.get("board") != context["board"]
            or decision.get("task_id") != context["task_id"] or decision.get("run_id") != str(context["run_id"])
            or (decision["request_id"], decision["fleet_id"], decision["key_id"]) != tuple(row[3:])
            or fleet_board_path(root, context["board"]) != Path(context["db"]).resolve()
            or review_digest(decision) != row[2]):
        return None
    try:
        _, _, policy = _authorize(root, RUN_CANCEL_VERB, decision)
    except (PermissionError, ValueError):
        return None
    return decision if permitted(policy, decision) else None


class WorkerTurnCancelled(Exception):
    """Raised only at a turn boundary in the selected managed worker."""


class TurnCancellation:
    def __init__(self, agent, context):
        self.agent = agent
        self.context = context
        self.done = threading.Event()
        self.decision = None
        self.thread = threading.Thread(target=self._watch, name="kanban-card-interrupt", daemon=True)

    def _read(self):
        path = Path(self.context["db"]).resolve()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.3)) as conn:
            conn.execute("BEGIN")
            return pending_for_worker(conn, self.context)

    def _watch(self):
        while not self.done.wait(1.0):
            try:
                decision = self._read()
            except (ValueError, OSError, sqlite3.Error):
                continue
            if decision and not self.done.is_set():
                self.decision = decision
                self.agent.interrupt(hard_cancel=True)
                return

    def checkpoint(self):
        if self.decision is None:
            try:
                decision = self._read()
                if decision is not None:
                    self.decision = decision
            except (ValueError, OSError, sqlite3.Error):
                pass
        if self.decision is not None:
            raise WorkerTurnCancelled()

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.done.set()
        self.thread.join()


def acknowledge_return(conn, context, observed_decision):
    """Called inside the bound worker's final transaction after its turn stack unwound."""
    from hermes_cli import kanban_db as kb

    decision = pending_for_worker(conn, context)
    if decision is None or (observed_decision is not None and decision != observed_decision):
        return False
    task_id, run_id = context["task_id"], context["run_id"]
    changed = conn.execute(
        "UPDATE tasks SET status='blocked', block_kind='needs_input', claim_lock=NULL, claim_expires=NULL, "
        "worker_pid=NULL, worker_started_at=NULL WHERE id=? AND status='running' AND current_run_id=? AND claim_lock=?",
        (task_id, run_id, context["claim_lock"]),
    ).rowcount
    if changed != 1:
        return False
    kb._end_run(conn, task_id, outcome="cancelled")
    kb._append_event(conn, task_id, "blocked", {"kind": "needs_input", "reason": "Operator cancelled the worker turn",
                     "request_id": decision["request_id"]}, run_id=run_id)
    written = conn.execute("UPDATE adele_run_cancellations SET returned_at=? WHERE request_id=? AND digest=? "
                           "AND returned_at IS NULL",
                           (int(time.time()), decision["request_id"], review_digest(decision))).rowcount
    if written != 1:
        raise RuntimeError("Worker turn receipt could not be recorded")
    return True
