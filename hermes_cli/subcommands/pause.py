"""``hermes pause`` / ``hermes resume`` — the global emergency stop.

``pause`` writes the ESTOP sentinel at ``$HERMES_HOME/ESTOP``; cron, kanban and new gateway
turns halt on their next check (in-flight work is never killed). Every local turn is a gateway
turn, so interactive CLI, TUI and Desktop turns are held too, with ``agent.estop.paused_reply``'s
notice. ``resume`` removes it and operation resumes on the next tick — no restart. Ported from gastownhall/gastown estop.go (MIT).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def _fleet_control(verb: str, request_path: Path | None = None) -> int:
    from gateway.control_socket import query_gateway_control
    from hermes_constants import get_hermes_home

    params = {}
    if request_path is not None:
        try:
            with request_path.open("rb") as stream:
                raw = stream.read(16 * 1024 + 1)
            if len(raw) > 16 * 1024:
                raise ValueError("File too large")
            params = json.loads(raw)
            if not isinstance(params, dict):
                raise ValueError("Expected a JSON object")
        except (OSError, ValueError, RecursionError):
            print("Unable to read the signed Adele request as a JSON object.")
            return 1
    result = query_gateway_control(get_hermes_home(), verb, params=params)
    if result is None:
        print("No authenticated Adele control response. Check the gateway and operator authorization.")
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") == "accepted" or result.get("state") == "available" else 1


def cmd_pause(args: argparse.Namespace) -> int:
    """Engage the global emergency stop."""
    if request_path := getattr(args, "signed_request", None):
        from gateway.adele_stop_control import STOP_VERB

        return _fleet_control(STOP_VERB, request_path)
    if getattr(args, "fleet_status", False):
        from gateway.adele_stop_control import STATUS_VERB

        return _fleet_control(STATUS_VERB)
    from agent.estop import engage, fleet_stop_notice, get_state, is_engaged

    if notice := fleet_stop_notice():
        print(notice)
        return 1
    reason = getattr(args, "reason", None)
    already = is_engaged()
    try:
        path = engage(reason=reason)
    except OSError:
        print("Unable to confirm pause: the emergency-stop sentinel could not be created.")
        return 1
    state = get_state() or {}
    verb = "Still paused" if already else "Hermes paused"
    detail = f" — reason: {state['reason']}" if state.get("reason") else ""
    print(f"⏸️  {verb}{detail}")
    print(f"    sentinel: {path}")
    print(
        "    Cron dispatch, kanban dispatch, and new gateway turns (messaging and interactive\n"
        "    CLI, TUI and Desktop turns alike) are on hold. In-flight work keeps running.\n"
        "    Run `hermes resume` to lift the pause.")
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    """Disengage the global emergency stop."""
    if review_path := getattr(args, "signed_review", None):
        from gateway.adele_stop_control import REVIEW_VERB

        return _fleet_control(REVIEW_VERB, review_path)
    if request_path := getattr(args, "signed_request", None):
        from gateway.adele_stop_control import REARM_VERB

        return _fleet_control(REARM_VERB, request_path)
    from agent.estop import disengage, fleet_stop_holds, is_engaged, sentinel_path

    lifted = disengage()
    if fleet_stop_holds():
        print("Unable to confirm resume: Adele fleet stop is active or its state cannot be verified.")
        return 1
    if is_engaged():
        print("Unable to confirm resume: an emergency-stop sentinel remains or cannot be checked.")
        return 1
    if lifted:
        print("▶️  Hermes resumed — dispatch picks up on the next tick.")
    else:
        print(f"Hermes is not paused (no sentinel at {sentinel_path()}).")
    return 0


def build_pause_parser(subparsers) -> None:
    """Attach the ``pause`` and ``resume`` subcommands to ``subparsers``."""
    pause_parser = subparsers.add_parser(
        "pause", help="Emergency stop: pause cron/kanban dispatch and new gateway turns",
        description="Engage the global emergency stop. Halts NEW work only — cron "
            "dispatch, kanban dispatch, and new gateway turns — until "
            "`hermes resume`. Interactive CLI, TUI and Desktop turns are gateway turns, so they "
            "are held too: each gets \"Hermes is paused\" with the reason. Turns already "
            "running finish; in-flight work is never killed.")
    pause_mode = pause_parser.add_mutually_exclusive_group()
    pause_mode.add_argument(
        "--reason", default=None, help="Optional reason stored in the sentinel and shown to users")
    pause_mode.add_argument(
        "--signed-request", type=Path, help="Submit a signed Adele fleet stop request")
    pause_mode.add_argument(
        "--fleet-status", action="store_true", help="Read the Adele fleet stop state from the local gateway")
    pause_parser.set_defaults(func=cmd_pause)

    resume_parser = subparsers.add_parser(
        "resume", help="Lift the emergency stop set by `hermes pause`",
        description="Remove the ESTOP sentinel; dispatch resumes on the next tick.")
    rearm_mode = resume_parser.add_mutually_exclusive_group()
    rearm_mode.add_argument(
        "--signed-request", type=Path, help="Submit a signed Adele rearm request after verified recovery review")
    rearm_mode.add_argument(
        "--signed-review", type=Path, help="Submit a signed Adele recovery review and return its reference")
    resume_parser.set_defaults(func=cmd_resume)
