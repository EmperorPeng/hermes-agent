"""Machine-readable operator transport to the Adele authority in WSL."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath
import subprocess
import sys
import time
from typing import Any
from uuid import uuid4

_PROTOCOL = "adele-control-v1"
_VERBS = {
    "card-approval-history": "adele-card-approval-history",
    "card-meeting-candidates": "adele-card-meeting-candidates",
    "card-project-records": "adele-card-project-records",
    "work-measurements": "adele-work-measurements",
    "document-passages": "adele-document-passages",
    "work-document-brief": "adele-work-document-brief",
    "work-document-prepare": "adele-work-document-prepare",
    "document-inspect": "adele-document-inspect",
    "document-publish": "adele-document-publish",
    "status": "adele-stop-status",
    "stop-receipt": "adele-stop-receipt",
    "task-status": "adele-task-status",
    "task-runs": "adele-task-runs",
    "presence-status": "adele-personal-presence",
    "presence-set": "adele-personal-presence-set",
    "task-stop-check": "adele-kanban-run-stop-inspect",
    "task-cancel": "adele-kanban-run-cancel",
    "task-review": "adele-task-review",
    "approve-task": "adele-kanban-completion-approve",
    "stop": "adele-emergency-stop",
    "review": "adele-recovery-review",
    "rearm": "adele-rearm",
    "reconcile-codex": "adele-codex-usage-reconcile",
    "codex-receipt": "adele-codex-usage-receipt",
    "reconcile-tool": "adele-tool-dispatch-reconcile",
    "observe-tool-exit": "adele-tool-exit-observe",
}
_READ_ACTIONS = {"status", "task-status", "task-runs", "task-review", "stop-receipt", "presence-status", "work-document-brief", "work-measurements",
                 "card-project-records", "card-meeting-candidates", "card-approval-history"}
_RUN_PROPOSALS = {"task-stop-prepare": "task-stop-check", "task-cancel-prepare": "task-cancel"}
_MAX_REQUEST = 16 * 1024
_MAX_REPLY = 512 * 1024
_EXIT_STATUS = {"available": 0, "prepared": 0, "accepted": 0, "rejected": 1, "unconfirmed": 1, "invalid_request": 2}


def _identifier(value) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 256


def valid_status_request_id(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value) is not None


def valid_board(board) -> bool:
    return isinstance(board, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", board) is not None


def valid_task_target(board, task_id) -> bool:
    return valid_board(board) and _identifier(task_id) and task_id.isprintable()


def valid_presence_snapshot(result, profile):
    observed, tenant = result.get("presence"), result.get("tenant")
    if (not isinstance(observed, dict) or result.get("profile") != profile or not valid_board(result.get("board"))
            or not isinstance(tenant, str) or len(tenant) > 256 or (tenant and not tenant.isprintable())
            or set(observed) != {"as_of", "mode", "source", "next_change", "configured", "configured_until"}):
        return False
    mode, source, now = observed["mode"], observed["source"], observed["as_of"]
    configured, until, change = observed["configured"], observed["configured_until"], observed["next_change"]
    if (type(now) is not int or now < 0 or configured not in ("auto", "available", "focus", "meeting", "away")
            or any(x is not None and (type(x) is not int or x < 0) for x in (until, change))
            or (configured == "auto" and until is not None) or (change is not None and change <= now)):
        return False
    if configured != "auto" and (until is None or until > now):
        return source == "operator" and mode == configured and change == until
    return ((source == "default" and mode == "available" and change is None) or
            (source == "outlook" and mode in ("available", "away", "busy", "meeting") and change is not None))


def valid_history_cursor(value):
    return (value == "start" or (isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}\.[a-f0-9]{64}", value) is not None
                                 and int(value.partition(".")[0]) <= 2**63 - 1))


def _valid_history_page(page, cursor):
    if page is None:
        return True
    if not isinstance(page, dict) or set(page) != {"items", "next_cursor"} or not isinstance(page["items"], list) or len(page["items"]) > 8:
        return False
    previous = 2**63 if cursor == "start" else int(cursor.partition(".")[0])
    for item in page["items"]:
        if (not isinstance(item, dict) or set(item) != {"id", "current", "work_state", "started_at", "ended_at", "last_heartbeat_at"}
                or type(item["id"]) is not int or not 0 < item["id"] < previous or type(item["current"]) is not bool
                or item["work_state"] not in ("in_progress", "waiting", "completed", "failed", "stopped", "unknown")
                or type(item["started_at"]) is not int or item["started_at"] < 0
                or any(x is not None and (type(x) is not int or x < 0) for x in (item["ended_at"], item["last_heartbeat_at"]))):
            return False
        previous = item["id"]
    token = page["next_cursor"]
    return token is None or (len(page["items"]) == 8 and valid_history_cursor(token) and token.startswith(str(previous) + "."))


def valid_stop_inspection(params) -> bool:
    if not isinstance(params, dict):
        return False
    run = params.get("run_id")
    return (valid_task_target(params.get("board"), params.get("task_id"))
            and valid_status_request_id(params.get("request_id"))
            and all(_identifier(params.get(k)) and params[k].isprintable() for k in ("fleet_id", "key_id"))
            and isinstance(run, str) and re.fullmatch(r"[1-9][0-9]{0,18}", run) is not None
            and int(run) <= 2**63 - 1)


def valid_cancel_target(params):
    # The board-local request ledger and this prefix give each ID exactly one home.
    if not valid_stop_inspection(params):
        return False
    board, _, unique_id = params["request_id"].partition(".")
    return board == params["board"] and bool(unique_id)


def _valid_cancel_receipt(params, receipt):
    if (not isinstance(receipt, dict) or receipt.get("request_id") != params.get("request_id")
            or not isinstance(receipt.get("decision_sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", receipt["decision_sha256"])
            or type(receipt.get("accepted_at")) is not int or receipt["accepted_at"] < 0
            or "worker_turn_returned_at" not in receipt):
        return False
    stamp = receipt["worker_turn_returned_at"]
    return stamp is None or (type(stamp) is int and stamp >= 0)


def _confirmed_inspection(params, result):
    if (not valid_stop_inspection(params) or not isinstance(result, dict) or result.get("state") != "available"
            or any(result.get(k) != params.get(k) for k in ("fleet_id", "request_id", "board", "task_id", "run_id", "key_id"))):
        return False
    observed = result.get("observation")
    if not isinstance(observed, dict):
        return False
    if observed == {"phase": "not_found"}:
        return True
    if "cancellation" in observed:
        if not _valid_cancel_receipt(params, observed["cancellation"]):
            return False
        if (observed["cancellation"]["worker_turn_returned_at"] is not None
                and (observed.get("phase"), observed.get("work_state")) != ("recorded_ended", "stopped")):
            return False
        observed = {k: v for k, v in observed.items() if k != "cancellation"}
    if set(observed) != {"phase", "work_state", "ended_at"}:
        return False
    if observed.get("work_state") not in ("in_progress", "completed", "waiting", "stopped", "failed", "unknown"):
        return False
    if observed.get("phase") == "recorded_ended":
        return type(observed.get("ended_at")) is int and observed["ended_at"] >= 0
    if observed["phase"] == "selected_current":
        return observed["work_state"] == "in_progress" and observed["ended_at"] is None
    return observed["phase"] == "no_longer_current" and observed["ended_at"] is None


def valid_receipt_query(params) -> bool:
    return (isinstance(params, dict) and set(params) == {"fleet_id", "key_id", "request_id", "stop_request_id", "reason_sha256"}
            and all(_identifier(params[k]) and params[k].isprintable() for k in ("fleet_id", "key_id", "stop_request_id"))
            and valid_status_request_id(params["request_id"]) and isinstance(params["reason_sha256"], str)
            and re.fullmatch(r"[a-f0-9]{64}", params["reason_sha256"]) is not None)


def _absolute_linux_path(value) -> bool:
    return (isinstance(value, str) and value.startswith("/") and not value.startswith("//")
            and "\0" not in value and ".." not in PurePosixPath(value).parts)


def _json_object(items):
    result = {}
    for field, value in items:
        if field in result:
            raise ValueError("duplicate Adele request field")
        result[field] = value
    return result


def _read_signed_request(fleet_id: str) -> dict[str, Any]:
    if sys.stdin.isatty():
        raise ValueError("Supply the Adele request as a JSON object on stdin")
    raw = sys.stdin.buffer.read(_MAX_REQUEST + 1)
    if len(raw) > _MAX_REQUEST:
        raise ValueError("Adele request exceeds its size limit")
    params = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_json_object)
    if (not isinstance(params, dict) or params.get("fleet_id") != fleet_id
            or not _identifier(params.get("request_id"))):
        raise ValueError("Adele request must identify the selected fleet and request")
    return params


def _response(args, params, outcome: str, *, code: str | None = None, result: dict | None = None) -> dict:
    body = {"protocol": _PROTOCOL, "action": args.action, "fleet_id": args.fleet_id,
            "request_id": params.get("request_id"), "outcome": outcome}
    if code is not None:
        body["code"] = code
    if result is not None:
        body["result"] = result
    return body


def _query_private_gateway(home: Path, verb: str, params: dict) -> dict | None:
    from gateway.control_socket import CONTROL_PROTOCOL_VERSION, _read_response_line
    from hermes_cli.gateway_runtime_discovery import connect_private
    import time

    # PR-backed card completion can take longer than a status read or latch update.
    timeout = 30.0 if verb in (_VERBS["approve-task"], _VERBS["document-inspect"], _VERBS["document-publish"],
                               _VERBS["work-document-brief"], _VERBS["work-document-prepare"], _VERBS["work-measurements"], _VERBS["document-passages"], _VERBS["card-project-records"]) else 2.0
    payload = {"protocol": CONTROL_PROTOCOL_VERSION, "id": 1, "verb": verb, "params": params}
    with connect_private(home, timeout) as peer:
        peer.sendall(json.dumps(payload, separators=(",", ":")).encode("ascii") + b"\n")
        raw = _read_response_line(lambda: peer.recv(65536), time.monotonic() + timeout)
    reply = json.loads(raw, object_pairs_hook=_json_object) if raw and len(raw) <= _MAX_REPLY else None
    if (not isinstance(reply, dict) or reply.get("ok") is not True
            or reply.get("id") != 1 or reply.get("protocol") != CONTROL_PROTOCOL_VERSION):
        return None
    result = reply.get("result")
    return result if isinstance(result, dict) else None


def _local_request(args, params) -> dict:
    try:
        result = _query_private_gateway(Path(args.gateway_home).resolve(strict=True), _VERBS[args.action], params)
    except (OSError, ValueError, RecursionError):
        result = None
    if result is None:
        return _response(args, params, "unconfirmed", code="gateway_unconfirmed")
    code = result.get("code")
    if args.action not in _READ_ACTIONS and result.get("status") == "rejected":
        if code == "invalid_signed_request":
            return _response(args, params, "rejected", code=code)
        if code == "operator_not_authorized" and result.get("request_id") == params["request_id"]:
            return _response(args, params, "rejected", code=code)
    if result.get("fleet_id") != args.fleet_id:
        return _response(args, params, "unconfirmed", code="fleet_unverified")
    if args.action == "codex-receipt":
        if _confirmed_codex_receipt(params, result):
            return _response(args, params, "available", result=result)
        return _response(args, params, "unconfirmed", code="codex_receipt_unavailable")
    if args.action == "document-passages":
        if _valid_passages_reply(params, result):
            return _response(args, params, "available", result=result)
        return _response(args, params, "unconfirmed", code="document_unconfirmed")
    if args.action in ("document-inspect", "document-publish"):
        from hermes_cli.kanban_desktop_document import confirmed
        publish = args.action == "document-publish"
        if confirmed(params, result, publish=publish):
            return _response(args, params, "accepted" if publish else "available", result=result)
        return _response(args, params, "unconfirmed", code="document_unconfirmed")
    if args.action == "task-stop-check":
        if _confirmed_inspection(params, result):
            return _response(args, params, "available", result=result)
        return _response(args, params, "unconfirmed", code="task_status_unavailable")
    if args.action in _READ_ACTIONS:
        if result.get("request_id") != params.get("request_id"):
            return _response(args, params, "unconfirmed", code="status_request_unverified")
        if _available_status(args.action, params, result):
            return _response(args, params, "available", result=result)
        if args.action == "stop-receipt":
            if any(result.get(k) != v for k, v in params.items()):
                return _response(args, params, "unconfirmed", code="stop_receipt_unavailable")
            known = {"review_key_unavailable", "stop_not_observed", "stop_receipt_mismatch"}
            return _response(args, params, "unconfirmed", code=code if code in known else "stop_receipt_unavailable")
        code = {"task-status": "task_status_unavailable", "task-runs": "task_status_unavailable", "task-review": "task_review_unavailable",
                "presence-status": "presence_unavailable", "work-document-brief": "work_brief_unavailable",
                "work-measurements": "work_brief_unavailable", "card-project-records": "project_records_unavailable",
                "card-meeting-candidates": "meeting_candidates_unavailable", "card-approval-history": "approval_history_unavailable"}.get(
            args.action, "stop_state_unavailable")
        if args.action == "task-review" and result.get("code") == "review_key_unavailable":
            code = "review_key_unavailable"
        return _response(args, params, "unconfirmed", code=code)
    if result.get("request_id") == params["request_id"]:
        if result.get("status") == "accepted":
            if not _matches_receipt(args.action, params, result):
                code = ("tool_review_unverified" if args.action in ("observe-tool-exit", "reconcile-tool")
                        else "control_receipt_unverified")
                return _response(args, params, "unconfirmed", code=code)
            return _response(args, params, "accepted", result=result)
        if result.get("status") == "rejected" and (code == "control_conflict" or
                (args.action == "work-document-prepare" and code in ("source_changed", "request_expired"))):
            return _response(args, params, "rejected", code=code, result=result)
    unavailable_codes = ("codex_usage_unavailable", "tool_journal_unavailable", "task_receipt_unavailable", "presence_unavailable")
    unavailable = code if code in unavailable_codes else "stop_state_unavailable"
    return _response(args, params, "unconfirmed", code=unavailable)


def _wsl_executable() -> Path:
    import ctypes

    buffer = ctypes.create_unicode_buffer(32768)
    size = ctypes.WinDLL("kernel32", use_last_error=True).GetWindowsDirectoryW(buffer, len(buffer))
    if not 0 < size < len(buffer):
        raise OSError("Unable to locate the Windows system directory")
    for directory in ("Sysnative", "System32"):
        candidate = Path(buffer.value) / directory / "wsl.exe"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("WSL executable unavailable")


def _valid_stop_state(stop) -> bool:
    return (isinstance(stop, dict) and _identifier(stop.get("authority_epoch"))
            and type(stop.get("latched")) is bool
            and type(stop.get("generation")) is int and stop["generation"] >= 1
            and type(stop.get("state_revision")) is int and stop["state_revision"] >= stop["generation"]
            and _identifier(stop.get("engaged_at")))


def _available_status(action, params, result) -> bool:
    if result.get("state") != "available":
        return False
    if action == "card-approval-history":
        from hermes_cli.kanban_desktop_card_approvals import COVERAGE, PAGE, valid_entry
        return (set(result) == set(params) | {"state", "tenant", "coverage", "entries", "checked_at", "next"}
                and all(result.get(k) == v for k, v in params.items()) and _identifier(result["tenant"])
                and type(result["checked_at"]) is int and 0 <= result["checked_at"] <= 8_640_000_000_000
                and result["coverage"] == COVERAGE and isinstance(result["entries"], list) and len(result["entries"]) <= PAGE
                and all(valid_entry(row) for row in result["entries"])
                and (result["next"] is None or (len(result["entries"]) == PAGE and result["next"] != "start"
                                               and valid_history_cursor(result["next"]))))
    if action == "card-meeting-candidates":
        if not all(result.get(k) == v for k, v in params.items()) or not _identifier(result.get("tenant")):
            return False
        return (result.get("snapshot") == "no_shared_review" or
                (result.get("snapshot") == "saved_availability_snapshot" and result.get("calendar_creation") == "not_recorded"
                 and isinstance(result.get("upcoming"), list) and len(result["upcoming"]) <= 10))
    if action == "card-project-records":
        return (all(result.get(k) == v for k, v in params.items()) and isinstance(result.get("entries"), list)
                and len(result["entries"]) <= 30 and _identifier(result.get("customer")) and _identifier(result.get("project")))
    if action == "work-document-brief":
        return (result.get("profile") == params["profile"] and result.get("after") == params["after"] and
                valid_board(result.get("board")) and isinstance(result.get("tenant"), str) and
                type(result.get("can_prepare")) is bool and isinstance(result.get("items"), list) and len(result["items"]) <= 16)
    if action == "work-measurements":
        return (result.get("profile") == params["profile"] and result.get("days") == params["days"]
                and valid_board(result.get("board")) and isinstance(result.get("tenant"), str)
                and isinstance(result.get("repeated"), list) and len(result["repeated"]) <= 20
                and isinstance(result.get("blocks"), list) and len(result["blocks"]) <= 5)
    if action == "presence-status":
        return valid_presence_snapshot(result, params["profile"])
    if action == "status":
        return "stop" in result and (result["stop"] is None or _valid_stop_state(result["stop"]))
    if action == "stop-receipt":
        recorded = result.get("recorded_stop")
        return (valid_receipt_query(params) and all(result.get(k) == v for k, v in params.items())
                and _valid_stop_state(recorded) and recorded["latched"])
    if result.get("board") != params["board"] or result.get("task_id") != params["task_id"]:
        return False
    if action == "task-runs":
        return result.get("cursor") == params["cursor"] and "history" in result and _valid_history_page(result["history"], params["cursor"])
    if action == "task-review":
        return result.get("key_id") == params["key_id"] and _valid_proposal(result.get("proposal"), params)
    if "task" not in result:
        return False
    task = result["task"]
    if task is None:
        return True  # Successful lookup on this board with no matching card.
    from session_rules.work_state import card_work_state

    if (not isinstance(task, dict) or not _identifier(task.get("status")) or type(task.get("operator_review")) is not bool
            or "last_event_id" not in task):
        return False
    event = task["last_event_id"]
    if event is not None and (type(event) is not int or event <= 0):
        return False
    return (task.get("work_state") == card_work_state(task["status"], task["operator_review"])
            and _valid_completion_receipt(task))


def _valid_proposal(draft, query) -> bool:
    from hermes_cli.kanban_operator_review import review_digest

    if not isinstance(draft, dict) or not isinstance(review := draft.get("review"), dict):
        return False
    card, sign = review.get("card"), draft.get("sign")
    if (not isinstance(card, dict) or card.get("id") != query["task_id"] or card.get("status") != "review"
            or card.get("operator_review") != 1 or not isinstance(sign, dict) or sign.get("protocol") != "adele-stop-v1"
            or sign.get("verb") != "adele-kanban-completion-approve"):
        return False
    decision = sign.get("params")
    identity = {"fleet_id", "board", "task_id", "key_id"}
    if (not isinstance(decision, dict) or set(decision) != identity | {"request_id", "review_digest", "valid_until"}
            or any(decision[k] != query[k] for k in identity) or not valid_status_request_id(decision["request_id"])):
        return False
    expires = decision["valid_until"]
    return (isinstance(expires, str) and re.fullmatch(r"[0-9]{1,12}", expires) is not None
            and int(time.time()) < int(expires) and decision["review_digest"] == review_digest(review))


def _valid_completion_receipt(task) -> bool:
    receipt = task.get("completion_receipt")
    if receipt is None:
        return True  # Older Gateways can still report the card state.
    if (not isinstance(receipt, dict) or not task["operator_review"] or task["status"] not in ("done", "archived")
            or type(task["last_event_id"]) is not int or not _identifier(receipt.get("request_id"))):
        return False
    review_event, event = receipt.get("review_event_id"), receipt.get("event_id")
    return (type(review_event) is int and type(event) is int and 0 < review_event < event <= task["last_event_id"]
            and all(isinstance(receipt.get(k), str) and re.fullmatch(r"[0-9a-f]{64}", receipt[k])
                    for k in ("review_digest", "decision_sha256")))


def _matches_stop_receipt(action, params, result) -> bool:
    stop = result.get("stop")
    if not _valid_stop_state(stop) or stop["latched"] != (action != "rearm"):
        return False
    if action == "stop":
        return True
    generation = params.get("generation")
    if type(generation) is not int or generation < 1 or params.get("authority_epoch") != stop["authority_epoch"]:
        return False
    if action == "review":
        return stop["generation"] == generation and _identifier(result.get("review_id"))
    return (stop["generation"] == generation + 1 and _identifier(params.get("review_id"))
            and result.get("review_id") == params["review_id"])


def _matches_receipt(action, params, result) -> bool:
    if action == "work-document-prepare":
        from hermes_cli.kanban_operator_review import review_digest
        return (result.get("proposal_id") == params["request_id"] and result.get("task_id") == params["task_id"]
                and _identifier(result.get("plan_task_id")) and type(result.get("replayed")) is bool
                and result.get("decision_sha256") == review_digest(params))
    if action == "presence-set":
        from hermes_cli.kanban_operator_review import review_digest
        from hermes_cli.kanban_presence_control import valid
        applied = result.get("applied_at")
        return (valid(params) and type(applied) is int and int(params["issued_at"]) <= applied < int(params["valid_until"])
                and type(result.get("replayed")) is bool and result.get("decision_sha256") == review_digest(params))
    if action == "task-cancel":
        from hermes_cli.kanban_operator_review import review_digest
        receipt = result.get("cancellation")
        return (valid_cancel_target(params) and _valid_cancel_receipt(params, receipt)
                and all(result.get(k) == params[k] for k in ("fleet_id", "request_id", "board", "task_id", "run_id", "key_id"))
                and receipt["decision_sha256"] == review_digest(params) and type(result.get("replayed")) is bool)
    if action == "approve-task":
        from hermes_cli.kanban_operator_review import review_digest

        receipt = result.get("completion_receipt")
        if (not isinstance(receipt, dict) or not valid_task_target(params.get("board"), params.get("task_id"))
                or any(result.get(k) != params[k] for k in ("board", "task_id"))
                or receipt.get("request_id") != params.get("request_id")
                or receipt.get("review_digest") != params.get("review_digest")
                or receipt.get("decision_sha256") != review_digest(params)):
            return False
        review_event, event = receipt.get("review_event_id"), receipt.get("event_id")
        return type(review_event) is int and type(event) is int and 0 < review_event < event
    if action != "observe-tool-exit" and type(result.get("replayed")) is not bool:
        return False
    if action in ("stop", "review", "rearm"):
        return _matches_stop_receipt(action, params, result)
    if action == "reconcile-codex":
        return _identifier(params.get("hold_id")) and result.get("hold_id") == params["hold_id"]
    if action not in ("observe-tool-exit", "reconcile-tool"):
        return False
    if not _identifier(params.get("receipt_id")) or result.get("receipt_id") != params["receipt_id"]:
        return False
    observation = result.get("exit_observation_id")
    if action == "observe-tool-exit":
        return isinstance(observation, str) and re.fullmatch(r"[0-9a-f]{32}", observation) is not None
    return (observation == params.get("exit_observation_id") and params.get("outcome") in ("applied", "no_effect")
            and result.get("outcome") == params["outcome"])


def _confirmed_codex_receipt(params, result):
    from hermes_cli.kanban_operator_review import review_digest
    return (result.get("state") == "available" and result.get("resolution") == "operator_reconciled"
            and result.get("hold_id") == params.get("hold_id") and result.get("request_id") == params["request_id"]
            and result.get("decision_sha256") == review_digest(params) and _identifier(result.get("operation"))
            and _identifier(result.get("resolved_at")))


def _valid_passages_reply(params, result):
    from hermes_cli.kanban_operator_review import review_digest
    return (result.get("state") == "available" and result.get("request_id") == params["request_id"]
            and result.get("response_to") == review_digest(params) and result.get("profile") == params["profile"]
            and valid_board(result.get("board")) and isinstance(result.get("cards"), list) and len(result["cards"]) <= 5)


def _valid_wsl_response(args, params, value, returncode: int) -> bool:
    if not isinstance(value, dict):
        return False
    outcome = value.get("outcome")
    if (value.get("protocol") != _PROTOCOL or value.get("action") != args.action
            or value.get("fleet_id") != args.fleet_id or value.get("request_id") != params.get("request_id")
            or not isinstance(outcome, str) or _EXIT_STATUS.get(outcome) != returncode):
        return False
    if outcome == "prepared":
        return False  # Preparation is local and never a Gateway reply.
    if outcome in {"accepted", "available"}:
        result = value.get("result")
        if not isinstance(result, dict) or result.get("fleet_id") != args.fleet_id:
            return False
        if args.action == "codex-receipt":
            return outcome == "available" and _confirmed_codex_receipt(params, result)
        if args.action == "document-passages":
            return outcome == "available" and _valid_passages_reply(params, result)
        if args.action in ("document-inspect", "document-publish"):
            from hermes_cli.kanban_desktop_document import confirmed
            publish = args.action == "document-publish"
            return outcome == ("accepted" if publish else "available") and confirmed(params, result, publish=publish)
        if args.action == "task-stop-check":
            return outcome == "available" and _confirmed_inspection(params, result)
        if args.action in _READ_ACTIONS:
            return (outcome == "available" and _available_status(args.action, params, result)
                    and result.get("request_id") == params.get("request_id"))
        if not _matches_receipt(args.action, params, result):
            return False
        return (outcome == "accepted" and result.get("status") == "accepted"
                and result.get("request_id") == params["request_id"])
    return True


def _forward_to_wsl(args, params) -> dict:
    try:
        command = [
            str(_wsl_executable()), "--distribution", args.wsl_distro, "--user", args.wsl_user,
            "--cd", "/", "--exec", args.wsl_python, "-I", "-m", "hermes_cli.adele_control",
            args.action, f"--fleet-id={args.fleet_id}", f"--gateway-home={args.gateway_home}",
        ]
        if args.action in _READ_ACTIONS and "request_id" in params:
            command.append(f"--request-id={params['request_id']}")
        if args.action in ("task-status", "task-review", "task-runs", "card-project-records", "card-meeting-candidates", "card-approval-history"):
            command.extend([f"--board={params['board']}", f"--task-id={params['task_id']}"])
        if args.action in ("card-meeting-candidates", "card-approval-history"):
            command.append(f"--work-profile={params['profile']}")
        if args.action in ("task-runs", "card-project-records", "card-approval-history"):
            command.append(f"--cursor={params['cursor']}")
        if args.action == "card-project-records":
            command.extend([f"--work-profile={params['profile']}", f"--record-mode={params['mode']}"])
        if args.action == "presence-status":
            command.append(f"--presence-profile={params['profile']}")
        if args.action == "work-document-brief":
            command.extend([f"--work-profile={params['profile']}", f"--work-after={params['after']}"])
        if args.action == "work-measurements":
            command.extend([f"--work-profile={params['profile']}", f"--history-days={params['days']}"])
        if args.action == "stop-receipt":
            command.extend([f"--stop-request-id={params['stop_request_id']}", f"--reason-sha256={params['reason_sha256']}"])
        if args.action in ("task-review", "stop-receipt"):
            command.append(f"--key-id={params['key_id']}")
        body = b"" if args.action in _READ_ACTIONS else json.dumps(
            params, ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8", errors="backslashreplace")
        environment = {key: value for key, value in os.environ.items() if key.upper() != "WSLENV"}
        completed = subprocess.run(
            command, input=body, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=45 if args.action in ("approve-task", "document-inspect", "document-publish", "work-document-brief", "work-document-prepare", "work-measurements", "document-passages", "card-project-records") else 20,
            env=environment, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        reply = (json.loads(completed.stdout, object_pairs_hook=_json_object)
                 if len(completed.stdout) <= _MAX_REPLY + 4096 else None)
    except subprocess.TimeoutExpired:
        return _response(args, params, "unconfirmed", code="wsl_timeout")
    except OSError:
        return _response(args, params, "unconfirmed", code="wsl_unavailable")
    except (ValueError, RecursionError):
        return _response(args, params, "unconfirmed", code="wsl_reply_unconfirmed")
    if _valid_wsl_response(args, params, reply, completed.returncode):
        return reply
    return _response(args, params, "unconfirmed", code="wsl_reply_unconfirmed")


def _approval_status(args, correlation) -> dict:
    """Compare the operator's original decision locally against a read-only task-status reply."""
    query = {"fleet_id": args.fleet_id, "request_id": correlation.get("request_id") or uuid4().hex}
    try:
        decision = _read_signed_request(args.fleet_id)
    except (OSError, ValueError, RecursionError):
        return _response(args, query, "invalid_request", code="invalid_signed_request")
    if (not valid_task_target(decision.get("board"), decision.get("task_id"))
            or not _identifier(decision.get("signature")) or not _identifier(decision.get("review_digest"))):
        return _response(args, query, "invalid_request", code="invalid_signed_request")
    query.update(board=decision["board"], task_id=decision["task_id"])
    reader = argparse.Namespace(**{**vars(args), "action": "task-status"})
    reply = _forward_to_wsl(reader, query) if os.name == "nt" else _local_request(reader, query)
    identity = {**query, "approval_request_id": decision["request_id"]}
    if reply.get("outcome") != "available":
        return _response(args, query, "unconfirmed", code=reply.get("code") or "task_status_unavailable", result=identity)
    task = reply["result"]["task"]
    if task is None or "completion_receipt" not in task:
        return _response(args, query, "unconfirmed", code="task_receipt_unavailable", result=identity)
    identity["work_state"] = task["work_state"]
    receipt = task["completion_receipt"]
    if receipt is None:
        return _response(args, query, "unconfirmed", code="approval_not_observed", result=identity)
    if not _matches_receipt("approve-task", decision, {**identity, "completion_receipt": receipt}):
        return _response(args, query, "unconfirmed", code="approval_receipt_mismatch", result=identity)
    return _response(args, query, "available", result={**identity, "completion_receipt": receipt})


def _stop_status(args, correlation) -> dict:
    query = {"fleet_id": args.fleet_id, "request_id": correlation.get("request_id") or uuid4().hex}
    try:
        original = _read_signed_request(args.fleet_id)
        reason = original.get("reason")
        if (set(original) != {"fleet_id", "request_id", "reason", "key_id", "signature"}
                or not isinstance(reason, str) or len(reason) > 1024 or not _identifier(original["signature"])):
            raise ValueError("Original signed stop required")
        query.update(stop_request_id=original["request_id"], key_id=original["key_id"],
                     reason_sha256=hashlib.sha256(reason.encode("utf-8")).hexdigest())
        if not valid_receipt_query(query):
            raise ValueError("Invalid stop parameters")
    except (OSError, ValueError, RecursionError):
        return _response(args, query, "invalid_request", code="invalid_signed_request")
    reader = argparse.Namespace(**{**vars(args), "action": "stop-receipt"})
    reply = _forward_to_wsl(reader, query) if os.name == "nt" else _local_request(reader, query)
    return _response(args, query, reply["outcome"], code=reply.get("code"),
                     result=reply.get("result") or {"stop_request_id": query["stop_request_id"]})


def _prepare_codex_reconciliation(args, params) -> dict:
    from hermes_cli.adele_codex_evidence import terminal_status

    query = {"fleet_id": args.fleet_id, "request_id": params.get("request_id") or uuid4().hex}
    reader = argparse.Namespace(**{**vars(args), "action": "status"})
    reply = _forward_to_wsl(reader, query) if os.name == "nt" else _local_request(reader, query)
    if reply["outcome"] != "available":
        return _response(args, query, reply["outcome"], code=reply.get("code"))
    hold = reply["result"].get("codex_usage")
    if not isinstance(hold, dict) or hold.get("state") != "pending" or hold.get("hold_id") != args.hold_id:
        return _response(args, query, "unconfirmed", code="pending_hold_unconfirmed")
    if not hold.get("turn_id"):
        return _response(args, query, "unconfirmed", code="provider_turn_unidentified")
    try:
        if sys.stdin.isatty():
            raise ValueError("Supply one terminal event on stdin")
        limit = 1024 * 1024
        raw = sys.stdin.buffer.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("Terminal event exceeds its size limit")
        event = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_json_object)
    except (ValueError, OSError, RecursionError):
        return _response(args, query, "invalid_request", code="invalid_terminal_event")
    state = terminal_status(hold, event)
    if state is None:
        return _response(args, query, "unconfirmed", code="terminal_event_mismatch")
    unsigned = {**query, "key_id": params["key_id"], "hold_id": args.hold_id,
                "evidence_ref": "sha256:" + hashlib.sha256(raw).hexdigest()}
    return _response(args, query, "prepared", result={
        "operation": hold["operation"], "terminal_status": state, "turn_id": hold["turn_id"],
        "sign": {"protocol": "adele-stop-v1", "verb": _VERBS["reconcile-codex"], "params": unsigned},
    })


def _execute(args) -> dict:
    params = {}
    prepare_codex = args.action == "reconcile-codex-prepare"
    if prepare_codex:
        if not isinstance(args.hold_id, str) or not re.fullmatch(r"[0-9a-f]{32}", args.hold_id):
            return _response(args, params, "invalid_request", code="invalid_hold_id")
    elif getattr(args, "hold_id", None) is not None:
        return _response(args, params, "invalid_request", code="invalid_hold_id")
    if args.action != "work-measurements" and getattr(args, "history_days", None) is not None:
        return _response(args, params, "invalid_request", code="invalid_target")
    if args.action != "card-project-records" and getattr(args, "record_mode", None) is not None:
        return _response(args, params, "invalid_request", code="invalid_target")
    if args.action in ("card-project-records", "card-meeting-candidates", "card-approval-history"):
        if not _identifier(args.work_profile) or not args.work_profile.isprintable() or args.work_after is not None:
            return _response(args, params, "invalid_request", code="invalid_target")
        params["profile"] = args.work_profile
        if args.action == "card-project-records":
            params["mode"] = args.record_mode or "current"
    elif args.action == "work-measurements":
        if not _identifier(args.work_profile) or not args.work_profile.isprintable() or args.history_days not in (7, 30) or args.work_after is not None:
            return _response(args, params, "invalid_request", code="invalid_target")
        params.update(profile=args.work_profile, days=args.history_days)
    elif args.action == "work-document-brief":
        after = args.work_after or "start"
        if not _identifier(args.work_profile) or not args.work_profile.isprintable() or not re.fullmatch(r"start|[1-9][0-9]{0,8}\.[a-f0-9]{64}", after):
            return _response(args, params, "invalid_request", code="invalid_target")
        params.update(profile=args.work_profile, after=after)
    elif getattr(args, "work_profile", None) is not None or getattr(args, "work_after", None) is not None:
        return _response(args, params, "invalid_request", code="invalid_target")
    profile = getattr(args, "presence_profile", None)
    if args.action == "presence-status":
        if not _identifier(profile) or not profile.isprintable():
            return _response(args, params, "invalid_request", code="invalid_target")
        params["profile"] = profile
    elif profile is not None:
        return _response(args, params, "invalid_request", code="invalid_target")
    if args.request_id is not None:
        queries = _READ_ACTIONS | {"approval-status", "stop-status", "reconcile-codex-prepare"} | _RUN_PROPOSALS.keys()
        if args.action not in queries or not valid_status_request_id(args.request_id):
            return _response(args, params, "invalid_request", code="invalid_status_request_id")
        params["request_id"] = args.request_id
    if prepare_codex or args.action in ("task-review", "stop-receipt") or args.action in _RUN_PROPOSALS:
        if not _identifier(args.key_id) or not args.key_id.isprintable():
            return _response(args, params, "invalid_request", code="invalid_review_key")
        params["key_id"] = args.key_id
    elif args.key_id is not None:
        return _response(args, params, "invalid_request", code="invalid_review_key")
    if args.action == "stop-receipt":
        params.update(fleet_id=args.fleet_id, request_id=params.get("request_id") or uuid4().hex,
                      stop_request_id=args.stop_request_id, reason_sha256=args.reason_sha256)
        if not valid_receipt_query(params):
            return _response(args, params, "invalid_request", code="invalid_stop_receipt_query")
    elif getattr(args, "stop_request_id", None) is not None or getattr(args, "reason_sha256", None) is not None:
        return _response(args, params, "invalid_request", code="invalid_stop_receipt_query")
    cursor = getattr(args, "cursor", None)
    if args.action in ("task-runs", "card-project-records", "card-approval-history"):
        if cursor is not None and not valid_history_cursor(cursor):
            return _response(args, params, "invalid_request", code="invalid_history_cursor")
        params["cursor"] = "start" if cursor is None else cursor
    elif cursor is not None:
        return _response(args, params, "invalid_request", code="invalid_history_cursor")
    if args.action in ("task-status", "task-review", "task-runs", "card-project-records", "card-meeting-candidates", "card-approval-history") or args.action in _RUN_PROPOSALS:
        if not valid_task_target(args.board, args.task_id):
            return _response(args, params, "invalid_request", code="invalid_task_target")
        params.update(board=args.board, task_id=args.task_id)
    elif args.board is not None or args.task_id is not None:
        return _response(args, params, "invalid_request", code="invalid_task_target")
    if not _identifier(args.fleet_id) or "\0" in args.fleet_id or not _absolute_linux_path(args.gateway_home):
        return _response(args, params, "invalid_request", code="invalid_target")
    if args.action in _RUN_PROPOSALS:
        prefix = args.board + "." if args.action == "task-cancel-prepare" else ""
        params.update(request_id=params.get("request_id") or prefix + uuid4().hex, fleet_id=args.fleet_id, run_id=args.run_id)
        validate = valid_cancel_target if args.action == "task-cancel-prepare" else valid_stop_inspection
        if not validate(params):
            return _response(args, params, "invalid_request", code="invalid_task_target")
        return _response(args, params, "prepared", result={"sign": {
            "protocol": "adele-stop-v1", "verb": _VERBS[_RUN_PROPOSALS[args.action]], "params": params}})
    if getattr(args, "run_id", None) is not None:
        return _response(args, params, "invalid_request", code="invalid_task_target")
    selectors = (args.wsl_distro, args.wsl_user, args.wsl_python)
    if os.name == "nt":
        if (not all(_identifier(part) and not part.startswith("-") and "\0" not in part for part in selectors)
                or args.wsl_user == "root" or not _absolute_linux_path(args.wsl_python)):
            return _response(args, params, "invalid_request", code="missing_wsl_target")
    elif os.name != "posix" or any(selectors) or os.geteuid() == 0:
        return _response(args, params, "invalid_request", code="unsupported_local_target")
    if prepare_codex:
        return _prepare_codex_reconciliation(args, params)
    if args.action == "approval-status":
        return _approval_status(args, params)
    if args.action == "stop-status":
        return _stop_status(args, params)
    if args.action in _READ_ACTIONS:
        params["fleet_id"] = args.fleet_id
        if args.action in ("presence-status", "work-document-brief", "work-measurements", "card-project-records", "card-meeting-candidates", "card-approval-history") and "request_id" not in params:
            params["request_id"] = uuid4().hex
    else:
        try:
            params = _read_signed_request(args.fleet_id)
            if args.action == "document-passages":
                from hermes_cli.kanban_desktop_passages import valid
                if not valid(params):
                    return _response(args, params, "invalid_request", code="invalid_target")
            if args.action == "task-stop-check" and not valid_stop_inspection(params):
                return _response(args, params, "invalid_request", code="invalid_task_target")
            if args.action == "task-cancel" and not valid_cancel_target(params):
                return _response(args, params, "invalid_request", code="invalid_task_target")
            if args.action == "approve-task" and not valid_task_target(params.get("board"), params.get("task_id")):
                return _response(args, params, "invalid_request", code="invalid_task_target")
        except (OSError, ValueError, RecursionError):
            return _response(args, params, "invalid_request", code="invalid_signed_request")
    return _forward_to_wsl(args, params) if os.name == "nt" else _local_request(args, params)


def command(args) -> int:
    result = _execute(args)
    print(json.dumps(result, ensure_ascii=True, separators=(",", ":")), flush=True)
    return _EXIT_STATUS[result["outcome"]]


def _add_arguments(parser) -> None:
    parser.add_argument("action", choices=(*_VERBS, "approval-status", "stop-status", "reconcile-codex-prepare", *_RUN_PROPOSALS),
                        help="Supply signed JSON on stdin for mutations, codex-receipt, approval-status, stop-status and task-stop-check")
    parser.add_argument("--fleet-id", required=True, help="Fleet identity configured by the operator")
    parser.add_argument("--request-id", help="Optional correlation ID for a query or a locally prepared proposal")
    parser.add_argument("--board", help="Explicit Kanban board slug for a card query")
    parser.add_argument("--task-id", help="Kanban card ID for a card query")
    parser.add_argument("--cursor", help="Continuation from task-runs (first page when omitted)")
    parser.add_argument("--presence-profile", help="Expected local operator profile for presence-status")
    parser.add_argument("--work-profile", help="Expected local operator profile for personal briefing or measurement reads")
    parser.add_argument("--history-days", type=int, choices=(7, 30), help="Historical window for work-measurements")
    parser.add_argument("--record-mode", choices=("current", "history", "pr-evidence"),
                        help="Return linked project decisions, replacement history or previously pinned PR metadata")
    parser.add_argument("--work-after", help="Continuation returned by work-document-brief")
    parser.add_argument("--run-id", help="Exact assigned run ID for task-stop-prepare or task-cancel-prepare")
    parser.add_argument("--key-id", help="Operator key for task-review, stop-receipt or a locally prepared proposal")
    parser.add_argument("--stop-request-id", help="Original emergency stop request ID for stop-receipt")
    parser.add_argument("--reason-sha256", help="Original stop reason SHA-256 for stop-receipt")
    parser.add_argument("--hold-id", help="Pending reservation for reconcile-codex-prepare (terminal event JSON on stdin)")
    parser.add_argument("--gateway-home", required=True, help="Absolute Linux home served by the target Gateway")
    parser.add_argument("--wsl-distro", help="Explicit WSL distribution for a Windows invocation")
    parser.add_argument("--wsl-user", help="Non-root Linux account for the WSL invocation")
    parser.add_argument("--wsl-python", help="Absolute Linux Python path with Hermes installed")
    parser.set_defaults(func=command)


def build_adele_control_parser(subparsers) -> None:
    _add_arguments(subparsers.add_parser("adele-control", help="Access the signed Adele control in WSL"))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="hermes adele-control")
    _add_arguments(parser)
    return command(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
