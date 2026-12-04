"""Issue and consume exact tool approvals requested by execution policy hooks."""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from approval.dispatch_journal import (
    DispatchRefusal, ToolCallIdentity, check_approval_can_start, digest, encode,
    run_dispatch, tool_journal, tool_payload,
)
from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)


class ToolIntentError(ValueError):
    """The caller has no current approval for the proposed dispatch."""


class ToolOutcomeUnknown(ToolIntentError):
    """The action may have started, with no reliable receipt."""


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
        with tool_journal() as conn:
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
    from approval.task_status import record_task

    owner = _owner()
    identity = ToolCallIdentity.from_ids(
        session_id=session_id, turn_id=turn_id, tool_call_id=tool_call_id, task_id=task_id)
    if identity is None:
        raise ToolIntentError("This tool call has no stable session, turn and call identity for approval.")
    payload = tool_payload(name, args)
    if redact_approval_display(payload, force=True) != payload:
        raise ToolIntentError("The full tool arguments cannot be shown safely for approval.")
    ttl = _get_approval_timeout()
    if ttl <= 0:
        raise ToolIntentError("The configured approval window is closed.")
    fleet_version = open_fleet_execution_version()
    # Identity survives local worker changes and approval retries. A new meaning
    # under the same call identity is a conflict, including across fleet generations.
    call_key = identity.key(lane)
    meaning = digest(encode([owner, task_id, rule_key, fleet_version, payload]))
    intent = _Intent(owner, call_key, secrets.token_hex(16), meaning, payload, fleet_version,
                     time.time() + ttl, time.monotonic() + ttl)
    with tool_journal() as conn:
        try:
            check_approval_can_start(conn, identity, lane)
        except DispatchRefusal as exc:
            raise ToolIntentError(str(exc)) from exc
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
        record_task(conn, identity, lane, name)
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
        context = description
        if task_id:
            context += f" (task {json.dumps(task_id, ensure_ascii=True)})"
        try:
            answer = request_exact_tool_approval(
                intent.payload, redact_approval_display(context, force=True), intent.challenge)
        except Exception:
            intent.transition("reviewing", "refused")
            raise
        if not answer.get("approved"):
            outcome = answer.get("outcome")
            status = {"timeout": "expired", "denied": "denied", "cancelled": "cancelled"}.get(outcome, "refused")
            intent.transition("reviewing", status)
            return answer.get("message") or "The tool call was denied."
        try:
            intent.require_current()
        except ToolIntentError:
            expired = time.time() >= intent.expires_at or time.monotonic() >= intent.deadline
            intent.transition("reviewing", "expired" if expired else "refused")
            raise
        intent.transition("reviewing", "approved")
        self._intent = intent
        return None

    def dispatch_verified(self, name: str, args: dict, execute, *, before_execute=None):
        """Claim once and run the reviewed action, preserving the caller's result type."""
        intent = self._intent
        if intent is None:
            return execute(args)

        if tool_payload(name, args) != intent.payload:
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

    def dispatch(self, name: str, args: dict, execute, *, identity: ToolCallIdentity | None = None,
                 delegated: bool = False):
        from tools.registry import tool_error

        def invoke(next_args):
            if not self.reviewed:
                return execute(next_args)
            try:
                return self.dispatch_verified(name, next_args, execute)
            except ToolOutcomeUnknown as exc:
                return tool_error(str(exc), status="outcome_unknown")
            except ToolIntentError as exc:
                return tool_error(str(exc))
            except (TypeError, ValueError):
                return tool_error("The arguments no longer match the reviewed tool call.")
            except (OSError, sqlite3.Error):
                return tool_error("The tool approval journal is unavailable.")

        approval = (self._intent.call_key, self._intent.challenge) if self._intent is not None else None
        try:
            return run_dispatch(identity, name, args, invoke, approval=approval, delegated=delegated)
        except DispatchRefusal as exc:
            return exc.as_tool_result()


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
