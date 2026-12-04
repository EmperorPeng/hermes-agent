"""Publish and inspect only the DOCX project copy bound to a recorded operator decision."""

import json
import os
from pathlib import Path
import re
import sqlite3
import time
from contextlib import closing
from urllib.parse import quote

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _owner
from hermes_cli.kanban_document_review import CONTRACT, _approved_review
from hermes_cli.kanban_document_storage import reopen_receipt, save_document
from hermes_cli.kanban_operator_review import _completion_receipt, fleet_board_path, review_digest


class DocumentScopeError(PermissionError):
    pass


def original(request):
    return {k: v for k, v in request.items() if k not in ("desktop_profile", "approval_event_id")}


def valid_request(request):
    from hermes_cli.adele_control import valid_task_target
    return (set(request) == {"desktop_profile", "approval_event_id", "board", "task_id", "fleet_id", "request_id",
                             "key_id", "review_digest", "signature", "valid_until"}
            and valid_task_target(request["board"], request["task_id"])
            and all(isinstance(request[k], str) and 0 < len(request[k]) <= 256 and request[k].isprintable() for k in request)
            and re.fullmatch(r"[1-9][0-9]{0,15}", request["approval_event_id"]) is not None)


def _scope(home, key, board, profile):
    scope = key.get("document_publication") if isinstance(key, dict) else None
    if (not isinstance(scope, dict) or scope.get("gateway_home") != str(home.resolve())
            or scope.get("profile") != profile or _owner() != profile
            or scope.get("board") != board or "tenant" not in scope
            or (scope["tenant"] is not None and not isinstance(scope["tenant"], str))
            or (os.environ.get("HERMES_TENANT") and os.environ["HERMES_TENANT"] != scope["tenant"])
            or os.environ.get("HERMES_KANBAN_TASK")):
        raise DocumentScopeError("Document publication scope is unavailable")
    return scope


def available_profile(root, home, policy, board, task, approval):
    from gateway.adele_stop_control import KANBAN_APPROVE_VERB
    profile = _owner()
    if not any(isinstance(key, dict) and key.get(KANBAN_APPROVE_VERB) is True and "document_publication" in key
               for key in policy["keys"].values()):
        return None
    try:
        with closing(sqlite3.connect(fleet_board_path(root, board).as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            row, binding, meta = _approved_review(conn, task, CONTRACT)
            if binding["approval_event_id"] != approval or not row["handoff_digest"] or not meta["document_versions"].get("project_publication"):
                return None
            key_id = conn.execute("SELECT json_extract(payload,'$.decision.key_id') FROM task_events WHERE id=?", (approval,)).fetchone()[0]
            key = policy["keys"].get(key_id)
            scope = _scope(home, key, board, profile)
            return profile if key.get(KANBAN_APPROVE_VERB) is True and row["tenant"] == scope["tenant"] else None
    except (ValueError, KeyError, OSError, TypeError, RuntimeError, sqlite3.Error):
        return None


def _work_source_status(conn, home, policy, request, tenant, versions):
    from hermes_cli.kanban_desktop_work_brief import scope_matches
    from hermes_cli.kanban_work_documents import review_sources

    grant = policy.get("work_documents")
    if (not scope_matches(grant, home, request["desktop_profile"]) or grant["board"] != request["board"]
            or grant["tenant"] != (tenant or "")):
        return None
    checked = int(time.time())
    try:
        sources = [s for s in versions["sources"] if (s.get("origin") or {}).get("provider") == "kanban-commitment"]
        plan = (versions.get("plan") or {}).get("task_id") or request["task_id"]
        if sources and not conn.execute("SELECT 1 FROM tasks WHERE id=? AND tenant IS ?", (plan, tenant)).fetchone():
            raise ValueError("Source plan unavailable")
        observations = review_sources(conn, plan, sources, tenant)
        counts = {"match": 0, "changed": 0, "unavailable": 0}
        deadlines = []
        for item in observations:
            counts[item["status"]] += 1
            if item["status"] != "unavailable" and item["work_status"] not in ("done", "archived"):
                due = item["current_due_at"]
                if due is not None:
                    if type(due) is not int or not 0 <= due <= 8_640_000_000_000:
                        raise ValueError("Invalid work deadline")
                    deadlines.append(due)
        return {"state": "available", "checked_at": checked, **counts, "earliest_active_due": min(deadlines, default=None)}
    except (KeyError, TypeError, ValueError, AttributeError, OSError, RuntimeError, sqlite3.Error):
        # An unreadable personal commitment must not invalidate the signed copy receipt.
        return {"state": "unavailable", "checked_at": checked}


def valid_work_source_status(value):
    if value is None:
        return True  # Older gateways and fleets without a personal work grant.
    if (not isinstance(value, dict) or type(value.get("checked_at")) is not int
            or not 0 <= value["checked_at"] <= 8_640_000_000_000):
        return False
    if value.get("state") == "unavailable":
        return set(value) == {"state", "checked_at"}
    return (value.get("state") == "available" and set(value) == {"state", "checked_at", "match", "changed", "unavailable", "earliest_active_due"}
            and all(type(value[k]) is int and 0 <= value[k] <= 2**31 - 1 for k in ("match", "changed", "unavailable"))
            and (value["earliest_active_due"] is None or (value["match"] + value["changed"] > 0
                 and type(value["earliest_active_due"]) is int and 0 <= value["earliest_active_due"] <= 8_640_000_000_000)))


def operate(root, home, policy, request, *, publish):
    scope = _scope(home, policy["keys"][request["key_id"]], request["board"], request["desktop_profile"])
    board, task, approval = request["board"], request["task_id"], int(request["approval_event_id"])
    path = fleet_board_path(root, board)
    digest = review_digest(original(request))
    with kb.scoped_current_board(board), closing(sqlite3.connect(path.as_uri() + ("?mode=rw" if publish else "?mode=ro"),
                                                               uri=True, timeout=1)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        row, binding, metadata = _approved_review(conn, task, CONTRACT)
        recorded = _completion_receipt(conn, request["fleet_id"], task)
        if (row["tenant"] != scope["tenant"] or not row["handoff_digest"] or not recorded
                or recorded["event_id"] != approval or binding["approval_event_id"] != approval
                or recorded["review_event_id"] != binding["review_event_id"] or recorded["decision_sha256"] != digest):
            raise ValueError("The selected file does not match this approved document")
        versions = metadata["document_versions"]
        publication, output = versions["project_publication"], versions["output"]
        versioned = publication["mode"] == "versioned"
        filename = publication["filename"].replace("{review_event_id}", str(binding["review_event_id"])) if versioned else publication["filename"]
        if (publication["mode"] not in ("original", "versioned") or publication["output_sha256"] != output["sha256"]
                or Path(filename).name != filename or Path(filename).suffix.lower() != ".docx"):
            raise ValueError("The signed decision has no valid publication target")
        uri = publication["directory_uri"].rstrip("/") + "/" + quote(filename, safe="")
        result = {**binding, "board": board, "profile": request["desktop_profile"], "tenant": scope["tenant"],
                  "decision_sha256": digest, "output_sha256": output["sha256"], "uri": uri}
        if publish:
            conn.rollback()
            # save_document checks the same tenant and exact approval again under its own write transaction.
            saved = save_document(conn, task, None, project_route=True, approval_event=approval, tenant=scope["tenant"])
            if saved["uri"] != uri or saved["output"] != output:
                raise ValueError("The save receipt does not match the signed output")
        else:
            result["work_sources"] = _work_source_status(conn, home, policy, request, row["tenant"], versions)
            event = conn.execute("SELECT id,payload FROM task_events WHERE task_id=? AND kind='document_saved' "
                                 "AND json_extract(payload,'$.approval_event_id')=? AND json_extract(payload,'$.uri')=? "
                                 "ORDER BY id LIMIT 1", (task, approval, uri)).fetchone()
            if event is None:
                return {**result, "save_event_id": None, "copy": "not_saved"}
            saved = {**json.loads(event["payload"]), "save_event_id": event["id"]}
        review = {**binding, "files": [{"role": "output", "expected": output}], "saved_copies": [saved]}
        copy = reopen_receipt(review, saved["save_event_id"])
        return {**result, "save_event_id": saved["save_event_id"], "copy": copy["status"]}


def confirmed(request, result, *, publish):
    if not valid_request(request) or not isinstance(result, dict):
        return False
    copy, event, uri = result.get("copy"), result.get("save_event_id"), result.get("uri")
    return (result.get("state") == "available" and valid_work_source_status(result.get("work_sources"))
            and all(result.get(k) == request[k] for k in ("request_id", "fleet_id", "board", "task_id"))
            and result.get("profile") == request["desktop_profile"] and result.get("approval_event_id") == int(request["approval_event_id"])
            and result.get("decision_sha256") == review_digest(original(request))
            and type(result.get("review_event_id")) is int and 0 < result["review_event_id"] < int(request["approval_event_id"])
            and isinstance(uri, str) and uri.startswith("file:///") and uri.isascii() and uri.isprintable() and len(uri) <= 16384
            and isinstance(result.get("output_sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", result["output_sha256"]) is not None
            and "tenant" in result and (result["tenant"] is None or isinstance(result["tenant"], str))
            and ((not publish and copy == "not_saved" and event is None) or
                 (copy in ("match", "changed", "missing", "unavailable") and type(event) is int and event > int(request["approval_event_id"]))))
