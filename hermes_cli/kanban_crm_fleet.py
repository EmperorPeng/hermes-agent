"""Bind each Outlook inquiry and its bridge operations across this host's Kanban boards."""

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3

from hermes_cli.home_data_layout import ADELE_RUNTIME_DIR
from hermes_cli.kanban_db_connect import _main_db_file
from hermes_constants import get_default_hermes_root


def _digest(parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _legacy_boards(root, current):
    from hermes_cli.kanban_db import kanban_home

    homes = {root, kanban_home()}
    profiles = root / "profiles"
    if profiles.is_dir():
        homes.update(p for p in profiles.iterdir() if p.is_dir())
    paths = {current}
    for home in homes:
        paths.add(home / "kanban.db")
        boards = home / "kanban" / "boards"
        if boards.is_dir():
            paths.update(p / "kanban.db" for p in boards.iterdir() if p.is_dir())
    return {p.resolve() for p in paths if p.is_file()}


def _adopt_legacy(db, root, current, config, request, route):
    from hermes_cli.kanban_crm_delivery import _validate_receipt, payload_digest

    # A route row predates the fleet ledger and was committed before an earlier POST.
    # Pending as well as confirmed deliveries may already have reached the bridge.
    for path in _legacy_boards(root, current):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as old:
            if not old.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                               "AND name='task_support_crm_routes'").fetchone():
                continue
            rows = old.execute(
                "SELECT c.task_id,c.case_key,r.url FROM task_support_crm c "
                "JOIN task_support_crm_routes r USING(task_id) JOIN tasks t ON t.id=c.task_id "
                "WHERE c.mailbox_id=? AND c.inquiry_id=? AND COALESCE(t.tenant,'')=?",
                (config["mailbox_id"], config["inquiry_id"], request["tenant"]),
            )
            for task, case, url in rows:
                if (path, task, case, url) != (current, config["task_id"], request["case_key"], route):
                    raise ValueError("An existing board already routed this Outlook inquiry to CRM")
                updates = old.execute("SELECT version,operation_id,payload,state,receipt FROM task_support_crm_updates "
                                      "WHERE task_id=? ORDER BY version", (task,))
                for version, operation, payload, state, receipt in updates:
                    digest = payload_digest(json.loads(payload))
                    saved = None
                    if state == "confirmed":
                        saved = _validate_receipt({"case_key": case, "operation_id": operation, "payload_sha256": digest},
                                                  json.loads(receipt))
                    db.execute("INSERT INTO operations VALUES (?,?,?,?)", (version, operation, digest, saved))


@contextmanager
def delivery_slot(board, config, request, route):
    """Commit a binding before POST. Serialize only deliveries for the same source inquiry."""
    filename = _main_db_file(board)
    if not filename:
        raise ValueError("CRM delivery requires an identifiable persistent Kanban board")
    current = Path(filename).resolve(strict=True)
    root = get_default_hermes_root().resolve(strict=True)
    directory = root / ADELE_RUNTIME_DIR / "crm-deliveries"
    directory.parent.mkdir(mode=0o700, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    key = _digest([request["tenant"], config["mailbox_id"], config["inquiry_id"]])
    ledger = directory / (key + ".db")
    if ledger.resolve() != ledger:
        raise ValueError("CRM delivery requires a host-local receipt ledger")
    owner = _digest([str(current), config["task_id"], request["case_key"], route])
    operation, version = request["operation_id"], request["payload"]["version"]
    with closing(sqlite3.connect(ledger, timeout=5)) as db:
        db.execute("PRAGMA synchronous=FULL")
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS owner (singleton INTEGER PRIMARY KEY, binding TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS operations (version INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, "
                       "payload_sha256 TEXT NOT NULL, receipt TEXT)")
            previous = db.execute("SELECT binding FROM owner WHERE singleton=1").fetchone()
            if not previous:
                _adopt_legacy(db, root, current, config, request, route)
                db.execute("INSERT INTO owner VALUES (1,?)", (owner,))
            elif previous[0] != owner:
                raise ValueError("This Outlook inquiry already belongs to a different CRM case or bridge")
            db.execute("INSERT OR IGNORE INTO operations(version,id,payload_sha256) VALUES (?,?,?)",
                       (version, operation, request["payload_sha256"]))
            bound = db.execute("SELECT id,payload_sha256 FROM operations WHERE version=?", (version,)).fetchone()
            if bound != (operation, request["payload_sha256"]):
                raise ValueError("A different CRM operation already owns this inquiry version")
        with db:
            db.execute("BEGIN IMMEDIATE")
            previous_record = None
            if version > 1:
                prior = db.execute("SELECT receipt FROM operations WHERE version=?", (version - 1,)).fetchone()
                if not prior or not prior[0]:
                    raise ValueError("The preceding CRM version has no fleet receipt yet")
                previous_record = json.loads(prior[0])["remote_record"]
            row = db.execute("SELECT receipt FROM operations WHERE version=?", (version,)).fetchone()
            yield db, json.loads(row[0]) if row[0] else None, previous_record
