"""An operator-signed correction bound to a single board and personal preference revision."""

import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone

from hermes_cli import kanban_attention as attention, kanban_db as kb
from hermes_cli.adele_control import valid_board, valid_status_request_id
from hermes_cli.kanban_commitments import _owner
from hermes_cli.kanban_operator_review import fleet_board_path, review_digest


class PresenceConflict(ValueError):
    pass


def revision(conn, profile, tenant):
    # Old boards remain readable until normal Kanban initialization installs revision tracking.
    installed = conn.execute("""SELECT COUNT(*) FROM sqlite_master WHERE
        (type='table' AND name IN ('work_presence_revisions','work_presence_decisions')) OR
        (type='trigger' AND tbl_name='work_attention_presence' AND name IN
            ('work_presence_insert_revision','work_presence_update_revision','work_presence_delete_revision'))""").fetchone()[0]
    if installed != 5:
        return None
    row = conn.execute("SELECT revision FROM work_presence_revisions WHERE owner=? AND tenant=?", (profile, tenant)).fetchone()
    return row[0] if row else "initial"


def valid(params):
    def number(field):
        value = params.get(field)
        return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,10}", value) is not None

    tenant, ident, board, rev = (params.get(k) for k in ("tenant", "request_id", "board", "revision"))
    return (valid_board(board) and valid_status_request_id(ident) and ident.startswith(board + ".") and len(ident) > len(board) + 1
            and all(isinstance(params.get(k), str) and params[k].isprintable() and 0 < len(params[k]) <= 256
                    for k in ("fleet_id", "key_id", "profile"))
            and isinstance(tenant, str) and len(tenant) <= 256 and (not tenant or tenant.isprintable())
            and (rev == "initial" or (isinstance(rev, str) and re.fullmatch(r"[a-f0-9]{32}", rev) is not None))
            and params.get("mode") in attention.PRESENCE and number("issued_at") and number("valid_until")
            and 0 < int(params["valid_until"]) - int(params["issued_at"]) <= 900
            and (params.get("mode_until") == "none" or (params["mode"] != "auto" and number("mode_until")
                 and int(params["mode_until"]) > int(params["issued_at"]))))


def permitted(policy, home, params):
    scope = policy["keys"][params["key_id"]].get("personal_presence_write")
    return (not os.environ.get("HERMES_KANBAN_TASK") and isinstance(scope, dict)
            and scope.get("gateway_home") == str(home.resolve()) and _owner() == params["profile"]
            and all(scope.get(k) == params[k] for k in ("board", "tenant", "profile")))


def apply(root, params):
    path = fleet_board_path(root, params["board"])
    digest = review_digest(params)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0.5)) as conn, kb.write_txn(conn):
        prior = conn.execute("SELECT decision_sha256,applied_at FROM work_presence_decisions WHERE request_id=?",
                             (params["request_id"],)).fetchone()
        if prior:
            if prior[0] != digest:
                raise PresenceConflict("Request ID already used")
            return {"decision_sha256": digest, "applied_at": prior[1], "replayed": True}
        now = int(time.time())
        if not int(params["issued_at"]) <= now < int(params["valid_until"]) or revision(conn, params["profile"], params["tenant"]) != params["revision"]:
            raise PresenceConflict("Expired or superseded request")
        until = params["mode_until"]
        if until != "none" and int(until) <= now:
            raise PresenceConflict("Mode expiry elapsed")
        expiry = None if until == "none" else datetime.fromtimestamp(int(until), timezone.utc).isoformat()
        attention.set_presence(conn, params["tenant"], params["mode"], expiry)
        conn.execute("INSERT INTO work_presence_decisions VALUES(?,?,?)", (params["request_id"], digest, now))
        return {"decision_sha256": digest, "applied_at": now, "replayed": False}
