"""Read-side work states shared by session goals, Kanban cards and worker attempts."""

from typing import Literal


WorkState = Literal["planned", "in_progress", "waiting", "awaiting_approval", "completed",
                    "failed", "stopped", "archived", "unknown"]


def goal_work_state(status: str, *, waiting: bool, confirmation_pending: bool) -> WorkState:
    if status == "active":
        return "waiting" if waiting else "in_progress"
    if status == "paused":
        return "awaiting_approval" if confirmation_pending else "waiting"
    if status == "done":
        return "completed"
    if status == "cleared":
        return "archived"
    return "unknown"


def card_work_state(status: str, operator_review: bool) -> WorkState:
    if status in {"triage", "todo", "ready"}:
        return "planned"
    if status == "running":
        return "in_progress"
    if status == "review" and operator_review:
        return "awaiting_approval"
    if status in {"blocked", "scheduled", "review"}:
        return "waiting"
    if status == "done":
        return "completed"
    if status == "archived":
        return "archived"
    return "unknown"


def run_work_state(status: str, outcome: str | None) -> WorkState:
    phase = outcome or status
    if phase in {"failed", "crashed", "timed_out", "spawn_failed", "gave_up"}:
        return "failed"
    if phase in {"reclaimed", "stale", "adele_stopped", "released", "cancelled"}:
        return "stopped"
    if phase in {"review_requested", "changes_requested", "blocked", "scheduled", "rate_limited"}:
        return "waiting"
    if phase in {"done", "completed"}:
        return "completed"
    if phase == "running":
        return "in_progress"
    return "unknown"
