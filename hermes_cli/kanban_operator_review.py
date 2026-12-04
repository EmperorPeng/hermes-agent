"""Bind operator acceptance to the card and review handoff stored on one board."""

import hashlib
import json
from pathlib import Path
import sqlite3
import time
import uuid
from contextlib import closing

from hermes_constants import get_default_hermes_root


class OperatorReviewRequired(ValueError):
    pass


def _completion_receipt(conn, fleet_id, task_id):
    row = conn.execute(
        "SELECT id, payload FROM task_events WHERE task_id=? AND kind='operator_completion_approved' "
        "ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(row[1])
    decision = payload.get("decision") if isinstance(payload, dict) else None
    if not isinstance(decision, dict) or decision.get("fleet_id") != fleet_id or decision.get("task_id") != task_id:
        raise ValueError("Stored approval belongs to an unverified task or fleet")
    return {"event_id": row[0], "review_event_id": payload.get("review_event"),
            "request_id": decision.get("request_id"), "review_digest": decision.get("review_digest"),
            "decision_sha256": review_digest(decision)}


def fleet_board_path(fleet_root: Path, board: str) -> Path:
    from hermes_cli import kanban_db as kb

    if kb._require_slug(board) != board:
        raise ValueError("Expected a canonical Kanban board slug")
    home = kb.kanban_home().resolve(strict=True)
    expected = home / "kanban.db" if board == kb.DEFAULT_BOARD else home / "kanban" / "boards" / board / "kanban.db"
    path = kb.kanban_db_path(board).resolve(strict=True)
    if not home.is_relative_to(fleet_root) or path != expected or not path.is_file():
        raise ValueError("Unable to identify the requested fleet board")
    return path


def _operator_run_progress(conn, task_id, current_run):
    from session_rules.work_state import run_work_state

    columns = {row[1] for row in conn.execute("PRAGMA table_info(task_runs)")}
    if not {"id", "task_id", "status", "started_at", "ended_at", "outcome"} <= columns:
        return {"state": "unsupported"}
    count, latest = conn.execute("SELECT COUNT(*), MAX(id) FROM task_runs WHERE task_id=?", (task_id,)).fetchone()
    run_id = current_run if current_run is not None else latest
    if run_id is None:
        return {"state": "available", "count": 0, "run": None}
    heartbeat = "last_heartbeat_at" if "last_heartbeat_at" in columns else "NULL"
    row = conn.execute(f"SELECT status, outcome, started_at, ended_at, {heartbeat} FROM task_runs "
                       "WHERE task_id=? AND id=?", (task_id, run_id)).fetchone()
    if row is None:
        return {"state": "unconfirmed"}
    status, outcome, start, end, last_heartbeat = row
    return {"state": "available", "count": count, "run": {"id": run_id, "current": current_run is not None,
            "work_state": run_work_state(status, outcome), "started_at": start, "ended_at": end,
            "last_heartbeat_at": last_heartbeat}}


def read_run_history(root, fleet_id, board, task_id, cursor):
    """A bounded keyset page over one card, pinned to the same tenant on continuation."""
    from session_rules.work_state import run_work_state

    path = fleet_board_path(root, board)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
        conn.execute("BEGIN")
        card = conn.execute("SELECT tenant, created_at, current_run_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        if card is None:
            return None
        tenant, created_at, current = card
        def page_cursor(anchor):
            return f"{anchor}." + review_digest([fleet_id, board, task_id, tenant, created_at, anchor])

        params = [task_id, tenant]
        before = ""
        if cursor != "start":
            anchor = int(cursor.partition(".")[0])
            if cursor != page_cursor(anchor):
                raise ValueError("History cursor belongs to a different card or tenant")
            before = " AND r.id < ?"
            params.append(anchor)
        columns = {col[1] for col in conn.execute("PRAGMA table_info(task_runs)")}
        heartbeat = "r.last_heartbeat_at" if "last_heartbeat_at" in columns else "NULL"
        rows = conn.execute(
            f"SELECT r.id,r.status,r.outcome,r.started_at,r.ended_at,{heartbeat} "
            "FROM task_runs r JOIN tasks t ON r.task_id=t.id WHERE t.id=? AND t.tenant IS ?" + before +
            " ORDER BY r.id DESC LIMIT 9", params,
        ).fetchall()
        return {"items": [{"id": key, "current": key == current, "work_state": run_work_state(state, outcome),
                           "started_at": start, "ended_at": end, "last_heartbeat_at": beat}
                          for key, state, outcome, start, end, beat in rows[:8]],
                "next_cursor": page_cursor(rows[7][0]) if len(rows) == 9 else None}


def read_run_stop_observation(root, board, task_id, run_id, inspection=None):
    """Inspect precisely the signed run. A closed board row is not an executor exit receipt."""
    from session_rules.work_state import run_work_state

    path = fleet_board_path(root, board)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
        conn.execute("BEGIN")
        card = conn.execute("SELECT current_run_id, status FROM tasks WHERE id=?", (task_id,)).fetchone()
        run = conn.execute("SELECT status, outcome, ended_at FROM task_runs WHERE task_id=? AND id=?",
                           (task_id, run_id)).fetchone()
        if card is None or run is None:
            return {"phase": "not_found"}
        status, outcome, ended_at = run
        if ended_at is not None:
            phase = "recorded_ended"
        elif card[0] == run_id and card[1] == "running" and status == "running":
            phase = "selected_current"
        else:
            phase = "no_longer_current"
        observation = {"phase": phase, "work_state": run_work_state(status, outcome), "ended_at": ended_at}
        if inspection:
            from hermes_cli.kanban_run_cancel import receipt
            cancellation = receipt(conn, inspection)
            if cancellation:
                observation["cancellation"] = cancellation
        return observation


def _operator_dependencies(conn, task_id, task_columns):
    from session_rules.work_state import card_work_state

    if "tenant" not in task_columns or not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_links'"
    ).fetchone():
        return {"state": "unsupported"}
    review = "linked.operator_review" if "operator_review" in task_columns else "0"
    graph = {"state": "available"}
    for group, anchor, target in (("parents", "child_id", "parent_id"), ("children", "parent_id", "child_id")):
        # Limit the neighbor identities disclosed by a one-card operator lookup to
        # direct peers on the same board and in its own tenant.
        joins = (f" FROM task_links edge JOIN tasks selected ON selected.id=edge.{anchor}"
                 f" JOIN tasks linked ON linked.id=edge.{target} WHERE selected.id=?"
                 " AND COALESCE(linked.tenant,'')=COALESCE(selected.tenant,'')")
        counts = conn.execute("SELECT COUNT(*), COUNT(CASE WHEN linked.status NOT IN ('done','archived') THEN 1 END)"
                              + joins, (task_id,)).fetchone()
        # Kanban releases a dependency for both done and archived. Show open peers first.
        rows = conn.execute(f"SELECT linked.id, linked.status, {review}" + joins +
                            " ORDER BY linked.status IN ('done','archived'), linked.id LIMIT 8", (task_id,))
        graph[group] = {"total": counts[0], "open": counts[1],
                        "items": [{"id": key, "work_state": card_work_state(status, bool(operator_review))}
                                  for key, status, operator_review in rows]}
    return graph


def read_task_status(fleet_root: Path, fleet_id: str, board: str, task_id: str) -> dict | None:
    """Read card state and its event cursor from one snapshot of the selected fleet board."""
    from session_rules.work_state import card_work_state

    path = fleet_board_path(fleet_root, board)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
        conn.execute("BEGIN")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
        # Boards predating operator reviews could only use the ordinary review workflow.
        review_column = "operator_review" if "operator_review" in columns else "0"
        current_run_column = "current_run_id" if "current_run_id" in columns else "NULL"
        row = conn.execute(
            f"SELECT status, {review_column}, (SELECT MAX(id) FROM task_events WHERE task_id=tasks.id), {current_run_column} "
            "FROM tasks WHERE id=?", (task_id,),
        ).fetchone()
        if row is None:
            return None
        status, review, last_event_id, current_run = row
        progress = _operator_run_progress(conn, task_id, current_run)
        dependencies = _operator_dependencies(conn, task_id, columns)
        receipt = _completion_receipt(conn, fleet_id, task_id) if review and status in ("done", "archived") else None
    if not isinstance(status, str) or not status.strip() or review not in (0, 1):
        raise ValueError("Invalid Kanban task state")
    return {"status": status, "operator_review": bool(review), "work_state": card_work_state(status, bool(review)),
            "last_event_id": last_event_id, "completion_receipt": receipt, "run_progress": progress,
            "dependencies": dependencies}


def snapshot(conn, task_id):
    task = conn.execute("SELECT id,title,body,status,priority,assignee,created_at,created_by,result,tenant,"
                        "current_run_id,claim_lock IS NOT NULL AS claimed,"
                        "workspace_kind,workspace_path,branch_name,project_id,operator_review,completion_contract "
                        "FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task or not task["operator_review"] or task["status"] != "review":
        raise OperatorReviewRequired("Submit this operator-reviewed card with kanban request-review first.")
    if task["claimed"] or task["current_run_id"] is not None:
        raise OperatorReviewRequired("A worker still holds the review card.")
    event = conn.execute("SELECT * FROM task_events WHERE task_id=? AND kind='review_requested' "
                         "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    run = event and conn.execute("SELECT id,task_id,profile,summary,metadata,started_at,ended_at,outcome "
                                 "FROM task_runs WHERE task_id=? AND id=? AND outcome='review_requested'",
                                 (task_id, event["run_id"])).fetchone()
    if not run or not (run["summary"] or "").strip():
        raise OperatorReviewRequired("A submitted review with a nonempty handoff summary is required.")
    from hermes_cli.kanban_document_review import DOCUMENT_CONTRACTS, document_versions
    quality = None
    if task["completion_contract"] in DOCUMENT_CONTRACTS:
        metadata = json.loads(run["metadata"] or "{}")
        try:
            versions = document_versions(conn, task_id, metadata, task["completion_contract"])
        except (ValueError, OSError) as exc:
            raise OperatorReviewRequired(f"Document review unavailable: {exc}") from exc
        if versions != metadata.get("document_versions"):
            raise OperatorReviewRequired("The submitted file versions changed. Submit a new document review.")
        if versions.get("plan") and versions.get("independent_reviewer"):
            from hermes_cli.kanban_document_quality import quality_status
            quality = quality_status(conn, task_id, event["id"])
            if (not quality or quality.get("verdict") != "accept" or quality["output"] != versions["output"]
                    or quality["reviewer"] != versions["independent_reviewer"]):
                raise OperatorReviewRequired("This revision requires acceptance by the designated document reviewer.")
    board = next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")
    root = get_default_hermes_root().resolve()
    if not board or not Path(board).resolve().is_relative_to(root):
        raise OperatorReviewRequired("Signed completion requires a board inside the configured fleet home.")
    from hermes_cli.kanban_commitments import commitment_snapshot
    from hermes_cli.kanban_support import closure_snapshot
    commitment = commitment_snapshot(conn, task_id)
    support = closure_snapshot(conn, task_id) if commitment else None
    return {
        **({"commitment": commitment} if commitment else {}),
        **({"customer_support": support} if support else {}),
        **({"independent_review": quality} if quality else {}),
        "board": str(Path(board).resolve()), "card": dict(task), "review_event": dict(event), "run": dict(run),
        "last_event": conn.execute("SELECT MAX(id) FROM task_events WHERE task_id=?", (task_id,)).fetchone()[0],
        "parents": [r[0] for r in conn.execute("SELECT parent_id FROM task_links WHERE child_id=? ORDER BY parent_id",
                                                (task_id,))],
        "attachments": [dict(r) for r in conn.execute("SELECT * FROM task_attachments WHERE task_id=? ORDER BY id",
                                                       (task_id,))],
        "comments": [dict(r) for r in conn.execute("SELECT * FROM task_comments WHERE task_id=? ORDER BY id",
                                                    (task_id,))],
    }


def document_handoff_digest(card, run):
    return review_digest({"task_id": card["id"], "title": card["title"], "tenant": card["tenant"],
                          "run_id": run["id"], "summary": run["summary"], "metadata": run["metadata"]})


def review_digest(review):
    data = json.dumps(review, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("ascii")
    return hashlib.sha256(data).hexdigest()


def proposal(review, fleet_id, key_id, *, board=None):
    from gateway.adele_stop_control import KANBAN_APPROVE_VERB
    params = {"request_id": uuid.uuid4().hex, "fleet_id": fleet_id, "key_id": key_id,
              "task_id": review["card"]["id"], "review_digest": review_digest(review),
              "valid_until": str(int(time.time()) + 900)}
    if board is not None:
        params["board"] = board
    return {"review": review, "sign": {"protocol": "adele-stop-v1", "verb": KANBAN_APPROVE_VERB, "params": params}}


def read_completion_proposal(root, fleet_id, board, task_id, key_id):
    from hermes_cli import kanban_db as kb
    path = fleet_board_path(root, board)
    with kb.scoped_current_board(board), closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        review = snapshot(conn, task_id)
    return proposal(review, fleet_id, key_id, board=board)


def submit_completion(root, decision):
    """Apply the authenticated decision using the normal board lifecycle and return its stored receipt."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    board, task_id = decision["board"], decision["task_id"]
    path = fleet_board_path(root, board)
    with kb.scoped_current_board(board), connect_closing(path, board=board) as conn:
        if not kb.complete_task(conn, task_id, signed_completion=decision):
            raise OperatorReviewRequired("The reviewed task could not complete.")
        receipt = _completion_receipt(conn, decision["fleet_id"], task_id)
        if receipt is None or receipt["decision_sha256"] != review_digest(decision):
            raise RuntimeError("Unable to confirm the stored Kanban approval receipt")
        return receipt


def require_current(review, params):
    now = int(time.time())
    if "board" in params and str(fleet_board_path(get_default_hermes_root().resolve(), params["board"])) != review["board"]:
        raise OperatorReviewRequired("The decision names a different board.")
    if (params["task_id"] != review["card"]["id"] or params["review_digest"] != review_digest(review)
            or not now < int(params["valid_until"]) <= now + 900):
        raise OperatorReviewRequired("The review changed or the signature expired. Open a new completion review.")


def authorize(review, params):
    from gateway.adele_stop_control import KANBAN_APPROVE_VERB, _authorize
    if not isinstance(params, dict):
        raise OperatorReviewRequired("Complete this card with kanban approve-completion and a signed decision.")
    try:
        subject, _, _ = _authorize(get_default_hermes_root().resolve(), KANBAN_APPROVE_VERB, params)
        require_current(review, params)
    except ImportError as exc:
        raise OperatorReviewRequired("Ed25519 verification requires the cryptography package.") from exc
    except (PermissionError, ValueError, TypeError) as exc:
        raise OperatorReviewRequired("The signature, review, or expiration is invalid. Open a new review.") from exc
    return subject


def already_approved(conn, task_id, decision):
    row = conn.execute("SELECT e.payload FROM task_events e JOIN tasks t ON t.id=e.task_id "
                       "WHERE t.id=? AND t.status IN ('done','archived') AND t.completed_at IS NOT NULL "
                       "AND e.kind='operator_completion_approved' "
                       "ORDER BY e.id DESC LIMIT 1", (task_id,)).fetchone()
    return bool(row and isinstance(decision, dict) and json.loads(row[0]).get("decision") == decision)


def require_unused_request(conn, subject, request_id):
    """Check retained decisions on this board under the completion write transaction."""
    used = conn.execute(
        "SELECT 1 FROM task_events WHERE kind='operator_completion_approved' AND json_valid(payload) "
        "AND json_extract(payload, '$.subject')=? AND json_extract(payload, '$.decision.request_id')=? LIMIT 1",
        (subject, request_id),
    ).fetchone()
    if used:
        raise OperatorReviewRequired("This operator request ID was already used on this board.")
