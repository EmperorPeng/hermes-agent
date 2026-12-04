"""Deliver versioned support updates to the operator's tenant-specific CRM bridge."""

import hashlib
from http.client import HTTPException, HTTPSConnection
import json
import os
import re
from urllib.parse import urlsplit

from hermes_cli import kanban_db as kb
from hermes_cli.config import load_config_readonly
from hermes_cli.kanban_commitments import _identity
from hermes_cli.kanban_support import customer_case
from hermes_cli.kanban_support_crm import _configuration, _require_source


def route_for(tenant):
    routes = (load_config_readonly().get("kanban") or {}).get("support_crm_routes", [])
    if not isinstance(routes, list) or any(not isinstance(r, dict) for r in routes):
        raise ValueError("Configure kanban.support_crm_routes as a list of tenant routes")
    matches = [r for r in routes if r.get("tenant") == (tenant or "")]
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("Configure exactly one CRM bridge for the selected tenant")
    route = matches[0]
    url = route.get("url")
    if not isinstance(url, str) or not url.isascii() or not url.isprintable():
        raise ValueError("Supply an absolute HTTPS CRM bridge URL")
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment):
        raise ValueError("CRM bridge URLs require HTTPS and cannot contain credentials, a query or a fragment")
    name = route.get("token_env")
    if not isinstance(name, str) or not re.fullmatch(r"HERMES_CRM_[A-Z0-9_]+", name):
        raise ValueError("Set token_env to a HERMES_CRM_ environment variable name")
    return url, name


def _pending_requests(conn, task_id, tenant):
    case = customer_case(conn, task_id, tenant)
    config = _configuration(conn, task_id)
    rows = conn.execute("SELECT operation_id,payload FROM task_support_crm_updates "
                        "WHERE task_id=? AND state='pending' ORDER BY version", (task_id,))
    for row in rows:
        _require_source(case, config["mailbox_id"], config["inquiry_id"])
        payload = json.loads(row["payload"])
        yield {"operation_id": row["operation_id"], "case_key": config["case_key"], "tenant": tenant or "",
               "payload_sha256": payload_digest(payload), "payload": payload}


def payload_digest(payload):
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def preview(conn, task_id, tenant):
    """Read the pending bridge requests under the caller's single board snapshot."""
    return {"task_id": task_id, "pending_requests": list(_pending_requests(conn, task_id, tenant))}


def _bind_route(conn, task_id, url):
    with kb.write_txn(conn):
        conn.execute("INSERT OR IGNORE INTO task_support_crm_routes(task_id,url) VALUES (?,?)", (task_id, url))
        bound = conn.execute("SELECT url FROM task_support_crm_routes WHERE task_id=?", (task_id,)).fetchone()[0]
        if bound != url:
            raise ValueError("This CRM case is already bound to a different bridge URL")


def _send(route, request):
    url, variable = route
    token = os.environ.get(variable, "").strip()
    if not token or not token.isascii() or not token.isprintable():
        raise ValueError(f"Set the CRM bridge credential in {variable}")
    parts = urlsplit(url)
    conn = HTTPSConnection(parts.hostname, parts.port, timeout=30)
    try:
        conn.request("POST", parts.path or "/", json.dumps(request, ensure_ascii=False).encode("utf-8"),
                     {"Content-Type": "application/json; charset=utf-8", "Authorization": "Bearer " + token,
                      "Idempotency-Key": request["operation_id"]})
        response = conn.getresponse()
        if response.status not in (200, 201):
            raise ValueError(f"CRM bridge returned HTTP {response.status}; operation remains pending")
        body = response.read(65537)
        if len(body) > 65536:
            raise ValueError("CRM bridge receipt exceeds 64 KiB")
        return json.loads(body.decode("utf-8"))
    except (HTTPException, OSError) as exc:
        raise ValueError("CRM bridge did not return a complete receipt; retry the same operation") from exc
    finally:
        conn.close()


def _validate_receipt(request, receipt):
    required = {"operation_id", "case_key", "payload_sha256", "remote_record", "remote_revision", "state"}
    if not isinstance(receipt, dict) or receipt.keys() != required or receipt["state"] != "persisted":
        raise ValueError("CRM bridge must return a persisted record receipt")
    for key in ("operation_id", "case_key", "payload_sha256"):
        if receipt[key] != request[key]:
            raise ValueError(f"CRM receipt disagrees on {key}")
    for key in ("remote_record", "remote_revision"):
        receipt[key] = _identity(receipt[key], key)
    return json.dumps(receipt, sort_keys=True)


def _confirm(conn, task_id, request, encoded):
    receipt = json.loads(encoded)
    with kb.write_txn(conn):
        row = conn.execute("SELECT state,receipt,version FROM task_support_crm_updates WHERE task_id=? AND operation_id=?",
                           (task_id, request["operation_id"])).fetchone()
        if not row:
            raise ValueError("CRM operation no longer exists")
        if row["state"] == "confirmed":
            if row["receipt"] != encoded:
                raise ValueError("CRM bridge returned conflicting receipts for the same operation")
            return
        previous = conn.execute("SELECT remote_record FROM task_support_crm_updates WHERE task_id=? AND version=?",
                                (task_id, row["version"] - 1)).fetchone()
        if row["version"] > 1 and (not previous or previous[0] != receipt["remote_record"]):
            raise ValueError("CRM case updates require a confirmed prior version of the same remote record")
        conn.execute("UPDATE task_support_crm_updates SET state='confirmed',remote_record=?,receipt=? WHERE operation_id=?",
                     (receipt["remote_record"], encoded, request["operation_id"]))
        kb._append_event(conn, task_id, "support_crm_confirmed",
                         {"operation_id": request["operation_id"], "version": row["version"],
                          "estimate_minutes": request["payload"]["estimate_minutes"]})


def deliver(conn, task_id, tenant, route):
    from hermes_cli.kanban_crm_fleet import delivery_slot

    confirmed = []
    while True:
        with kb.write_txn(conn):
            request = next(_pending_requests(conn, task_id, tenant), None)
            if not request:
                break
            config = _configuration(conn, task_id)
        with delivery_slot(conn, config, request, route[0]) as (ledger, receipt, previous_record):
            _bind_route(conn, task_id, route[0])
            if receipt is None:
                receipt = _send(route, request)
            encoded = _validate_receipt(request, receipt)
            if previous_record is not None and receipt["remote_record"] != previous_record:
                raise ValueError("CRM receipt does not refer to the preceding version's remote record")
            ledger.execute("UPDATE operations SET receipt=? WHERE version=?", (encoded, request["payload"]["version"]))
        _confirm(conn, task_id, request, encoded)
        confirmed.append(request["operation_id"])
    return confirmed
