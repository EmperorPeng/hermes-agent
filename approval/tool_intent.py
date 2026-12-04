"""Issue and consume exact tool approvals requested by execution policy hooks."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from approval.intent_journal import open_intent_journal
from hermes_cli.sqlite_util import transaction
from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)


class ToolIntentError(ValueError):
    """The caller has no current approval for the proposed dispatch."""


class ToolOutcomeUnknown(ToolIntentError):
    """The action may have started, with no reliable receipt."""


def _schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tool_approvals (
            call_key TEXT PRIMARY KEY, challenge TEXT NOT NULL UNIQUE, meaning TEXT NOT NULL,
            status TEXT NOT NULL, expires_at REAL NOT NULL, updated_at REAL NOT NULL
        )
    """)


def _journal():
    return transaction(open_intent_journal(_schema), immediate=True)


def _encode(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _payload(name: str, args: dict) -> str:
    from tools.arg_coercion import coerce_tool_args

    copied = json.loads(_encode(args))
    return _encode({"tool": name, "arguments": coerce_tool_args(name, copied)})


def _owner() -> tuple[str, str]:
    from approval.context import get_current_session_key

    return str(get_hermes_home().resolve()), get_current_session_key(default="")


@dataclass(frozen=True)
class _Intent:
    owner: tuple[str, str]
    call_key: str
    challenge: str
    meaning: str
    payload: str
    fleet_version: str | None
    expires_at: float
    deadline: float

    def require_current(self) -> None:
        from agent.estop import FleetExecutionBlocked, require_fleet_execution_version
        from tools.context import is_interrupted

        if time.time() >= self.expires_at or time.monotonic() >= self.deadline:
            raise ToolIntentError("The tool approval window expired.")
        if _owner() != self.owner or is_interrupted():
            raise ToolIntentError("This tool call lost its execution context.")
        try:
            require_fleet_execution_version(self.fleet_version)
        except FleetExecutionBlocked as exc:
            raise ToolIntentError(str(exc)) from exc

    def transition(self, previous: str, current: str) -> None:
        with _journal() as conn:
            row = conn.execute(
                """UPDATE tool_approvals SET status=?, updated_at=?
                   WHERE call_key=? AND challenge=? AND meaning=? AND status=?""",
                (current, time.time(), self.call_key, self.challenge, self.meaning, previous),
            )
            if row.rowcount != 1:
                raise ToolIntentError("This tool approval is no longer available.")


def _prepare(name: str, args: dict, rule_key: str, *, session_id: str, turn_id: str,
             tool_call_id: str, task_id: str, lane: str) -> _Intent:
    from agent.estop import open_fleet_execution_version
    from agent.redact import redact_approval_display
    from approval.context import _get_approval_timeout

    owner = _owner()
    if not ((session_id or owner[1]) and turn_id and tool_call_id):
        raise ToolIntentError("This tool call has no stable session, turn and call identity for approval.")
    payload = _payload(name, args)
    if redact_approval_display(payload, force=True) != payload:
        raise ToolIntentError("The full tool arguments cannot be shown safely for approval.")
    ttl = _get_approval_timeout()
    if ttl <= 0:
        raise ToolIntentError("The configured approval window is closed.")
    fleet_version = open_fleet_execution_version()
    # Identity survives local worker changes and approval retries. A new meaning
    # under the same call identity is a conflict, including across fleet generations.
    call_scope = [owner[0], session_id or owner[1], turn_id, tool_call_id]
    if lane:
        call_scope.append(lane)
    call_key = _hash(_encode(call_scope))
    meaning = _hash(_encode([owner, task_id, rule_key, fleet_version, payload]))
    intent = _Intent(owner, call_key, secrets.token_hex(16), meaning, payload, fleet_version,
                     time.time() + ttl, time.monotonic() + ttl)
    with _journal() as conn:
        row = conn.execute("SELECT meaning, status FROM tool_approvals WHERE call_key=?", (call_key,)).fetchone()
        if row is not None:
            if row["meaning"] != meaning:
                raise ToolIntentError("This tool call ID is already bound to different execution details.")
            if row["status"] == "dispatching":
                raise ToolIntentError("This tool call was dispatched and its outcome may be unknown.")
            raise ToolIntentError(f"This tool call was already submitted for approval ({row['status']}).")
        conn.execute(
            "INSERT INTO tool_approvals VALUES (?, ?, ?, 'reviewing', ?, ?)",
            (call_key, intent.challenge, meaning, intent.expires_at, time.time()),
        )
    return intent


class ToolApprovalSlot:
    """Carries the permit from a policy hook to its own dispatch boundary."""

    def __init__(self, *, lane: str = ""):
        self._intent: _Intent | None = None
        self._lane = lane

    @property
    def reviewed(self) -> bool:
        return self._intent is not None

    def review(self, name: str, args: dict, description: str, rule_key: str, *,
               session_id: str, turn_id: str, tool_call_id: str, task_id: str) -> str | None:
        from agent.redact import redact_approval_display
        from approval.gate import request_exact_tool_approval

        intent = _prepare(name, args, rule_key, session_id=session_id, turn_id=turn_id,
                          tool_call_id=tool_call_id, task_id=task_id, lane=self._lane)
        answer = request_exact_tool_approval(
            intent.payload, redact_approval_display(description, force=True), intent.challenge)
        if not answer.get("approved"):
            intent.transition("reviewing", "denied")
            return answer.get("message") or "The tool call was denied."
        intent.require_current()
        intent.transition("reviewing", "approved")
        self._intent = intent
        return None

    def dispatch_verified(self, name: str, args: dict, execute, *, before_execute=None):
        """Claim once and run the reviewed action, preserving the caller's result type."""
        intent = self._intent
        if intent is None:
            return execute(args)

        if _payload(name, args) != intent.payload:
            raise ToolIntentError("Tool arguments or execution target changed after approval. Request a new review.")
        intent.require_current()
        intent.transition("approved", "dispatching")
        try:
            intent.require_current()
            if before_execute is not None:
                before_execute()
                intent.require_current()
        except Exception:
            intent.transition("dispatching", "refused")
            raise

        # A crash or exception leaves dispatching durable. Returned is only
        # a handler receipt, not proof that an external service applied the effect.
        try:
            result = execute(json.loads(intent.payload)["arguments"])
        except Exception:
            logger.exception("Reviewed tool %s failed after dispatch started", name)
            raise ToolOutcomeUnknown("The tool's outcome is unknown. Check the target before retrying.") from None
        try:
            intent.transition("dispatching", "returned")
        except (ToolIntentError, OSError, sqlite3.Error):
            raise ToolOutcomeUnknown(
                "The tool returned, but its receipt could not be recorded. Check the target before retrying."
            ) from None
        return result

    def dispatch(self, name: str, args: dict, execute):
        if not self.reviewed:
            return execute(args)
        from tools.registry import tool_error

        try:
            return self.dispatch_verified(name, args, execute)
        except ToolIntentError as exc:
            return tool_error(str(exc))
        except (TypeError, ValueError):
            return tool_error("The arguments no longer match the reviewed tool call.")
        except (OSError, sqlite3.Error):
            return tool_error("The tool approval journal is unavailable.")


_active_slot: ContextVar[ToolApprovalSlot | None] = ContextVar("active_tool_approval_slot", default=None)


@contextmanager
def capture_tool_approval(slot: ToolApprovalSlot):
    token = _active_slot.set(slot)
    try:
        yield
    finally:
        _active_slot.reset(token)


def current_tool_approval() -> ToolApprovalSlot | None:
    return _active_slot.get()
