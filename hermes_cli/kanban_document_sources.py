"""Find local project files and capture the chosen revisions on a document plan."""

from contextlib import ExitStack, nullcontext
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import stat
from urllib.parse import unquote

from gateway.attachment_privacy import AttachmentPrivacyError, validate_attachment_bytes, validate_attachment_name
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_document_review import PLAN_CONTRACT, _attachment_version, _task_directory, read_version_bytes


def _project_root(directory):
    root = Path(directory).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Choose an existing project directory")
    return root


def find_sources(directory, query, limit):
    root = _project_root(directory)
    terms = query.casefold().split()
    if not terms or limit < 1:
        raise ValueError("Supply a search term and a positive result limit")
    matches = []
    unavailable = 0

    def on_error(_):
        nonlocal unavailable
        unavailable += 1

    def original_directory(path):
        try:
            return not path.is_symlink() and path.resolve(strict=True) == path
        except (OSError, RuntimeError):
            on_error(None)
            return False

    for current, dirs, names in os.walk(root, onerror=on_error):
        folder = Path(current)
        if not original_directory(folder):
            dirs.clear()
            continue
        dirs[:] = sorted(name for name in dirs if not name.startswith(".") and original_directory(folder / name))
        for name in sorted(names):
            path = folder / name
            relative = path.relative_to(root).as_posix()
            if name.startswith(".") or not all(term in relative.casefold() for term in terms):
                continue
            try:
                validate_attachment_name(name)
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or path.resolve(strict=True) != path:
                    continue
            except AttachmentPrivacyError:
                continue
            except OSError:
                unavailable += 1
                continue
            if len(matches) == limit:
                return {"matches": matches, "more": True, "unavailable": unavailable}
            matches.append({"path": relative, "size": info.st_size, "modified_ns": info.st_mtime_ns})
    return {"matches": matches, "more": False, "unavailable": unavailable}


def _relative_file(root, relative):
    relative = Path(relative)
    if (not relative.parts or relative.anchor or ".." in relative.parts
            or (os.name == "nt" and any(":" in part for part in relative.parts))):
        raise ValueError("Select a relative file inside the project directory")
    return root / relative


def import_source(conn, task_id, directory, relative, author):
    root = _project_root(directory)
    path = _relative_file(root, relative)
    validate_attachment_name(path.name)
    uri = path.as_uri()
    if kb.redact_review_value(str(path)) != str(path) or kb.redact_review_value(uri) != uri:
        raise ValueError("The source location contains protected information")
    data = read_version_bytes(path)
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return store_source_snapshot(conn, task_id, path.name, data, mime, {"uri": uri}, author)


def require_open_plan(conn, task_id):
    task = kb.get_task(conn, task_id)
    if not task or task.completion_contract != PLAN_CONTRACT or task.status in ("review", "done", "archived"):
        raise ValueError("Import source files on an open document plan before review")


def store_source_snapshot(conn, task_id, name, data, mime, origin, author, *, cleanup=None):
    validate_attachment_bytes(data, filename=name, mime=mime)
    digest = hashlib.sha256(data).hexdigest()
    snapshot = {**origin, "sha256": digest, "size": len(data)}
    with (ExitStack() if cleanup is None else nullcontext(cleanup)) as files, kb.write_txn(conn, allow_nested=cleanup is not None):
        require_open_plan(conn, task_id)
        directory = _task_directory(conn, task_id)
        if directory.resolve() != directory:
            raise ValueError("The document plan attachment directory has been redirected")
        previous = conn.execute(
            "SELECT e.payload, a.id FROM task_events e JOIN task_attachments a ON a.task_id=e.task_id "
            "AND a.id=json_extract(e.payload,'$.attachment_id') WHERE e.task_id=? AND e.kind='document_source_imported' "
            "AND json_extract(e.payload,'$.uri')=? AND json_extract(e.payload,'$.sha256')=? ORDER BY e.id DESC LIMIT 1",
            (task_id, origin["uri"], digest),
        ).fetchone()
        if previous:
            try:
                version, size, _ = _attachment_version(conn, directory, previous["id"], output=False)
                receipt = json.loads(previous["payload"])
                if (digest == version["sha256"] and size == len(data)
                        and receipt == {**snapshot, "attachment_id": previous["id"]}):
                    return receipt
            except (OSError, ValueError):
                pass  # A missing or damaged board copy gets a new attachment ID.
        stored, stream = files.enter_context(kb.new_attachment_file(directory, kb._safe_attachment_name(name)))
        stream.write(data)
        stream.close()
        attachment_id = kb.add_attachment(conn, task_id, filename=stored.name, stored_path=str(stored),
                                          content_type=mime, size=len(data), uploaded_by=author)
        receipt = {**snapshot, "attachment_id": attachment_id}
        kb._append_event(conn, task_id, "document_source_imported", receipt)
        return receipt


def _original_state(root, version, remote_readers):
    origin = version.get("origin")
    if not origin:
        return {"status": "untracked"}
    provider = origin.get("provider")
    if provider:
        compare = remote_readers.get(provider)
        return compare(version) if compare else {"status": "remote_not_checked"}
    if root is None:
        return {"status": "local_not_checked"}
    prefix = root.as_uri()
    if not prefix.endswith("/"):
        prefix += "/"
    uri = origin["uri"]
    if not uri.startswith(prefix):
        return {"status": "outside_directory"}
    try:
        path = _relative_file(root, unquote(uri[len(prefix):], errors="strict"))
        if path.as_uri() != uri:
            raise ValueError("Source URI does not identify a canonical project file")
        data = read_version_bytes(path)
    except FileNotFoundError:
        return {"status": "missing"}
    except (OSError, ValueError, RuntimeError) as exc:
        return {"status": "unavailable", "error": str(exc)}
    digest = hashlib.sha256(data).hexdigest()
    return {"status": "match" if digest == version["sha256"] else "changed",
            "observed_sha256": digest, "observed_size": len(data)}


def source_impact(review, directory, remote_readers, derived):
    """Compare live originals within the selected root and identify handoffs derived from this plan."""
    root = _project_root(directory) if directory else None
    originals = []
    for entry in review["files"]:
        if entry["role"] not in ("source", "template"):
            continue
        version = entry["expected"]
        original = next((item for item in review.get("work_source_status", [])
                         if item["attachment_id"] == version["attachment_id"]), None)
        if (version.get("origin") or {}).get("provider") == "kanban-project-passage":
            check = next((item for item in review.get("project_citations", [])
                          if item["attachment_id"] == version["attachment_id"]), None)
            original = {"status": check["status"]} if check else None
        originals.append({"role": entry["role"], "attachment_id": version["attachment_id"],
                          "filename": version["filename"], "expected_sha256": version["sha256"],
                          "uri": (version.get("origin") or {}).get("uri"),
                          **(original or _original_state(root, version, remote_readers))})
    statuses = {item["status"] for item in originals}
    result = "match"
    if statuses & {"changed", "missing", "unavailable_or_changed", "different_project"}:
        result = "needs_review"
    elif statuses != {"match"}:
        result = "incomplete"
    return {"status": result, "originals": originals, "production_cards": derived}


def derived_production_cards(conn, review):
    plan = review.get("plan") or review
    derived = []
    for child in conn.execute(
        "SELECT json_extract(e.payload,'$.production_task_id') AS id, t.status FROM task_events e "
        "LEFT JOIN tasks t ON t.id=json_extract(e.payload,'$.production_task_id') "
        "WHERE e.task_id=? AND e.kind='document_production_created' AND json_extract(e.payload,'$.review_event_id')=?",
        (plan["task_id"], plan["review_event_id"]),
    ):
        handoffs = []
        for row in conn.execute(
            "SELECT e.id, r.metadata FROM task_events e JOIN task_runs r ON r.id=e.run_id AND r.task_id=e.task_id "
            "WHERE e.task_id=? AND e.kind='review_requested' ORDER BY e.id", (child["id"],),
        ):
            versions = json.loads(row["metadata"])["document_versions"]
            handoffs.append({"review_event_id": row["id"], "output": versions["output"]})
        copies = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='document_saved' ORDER BY id",
                              (child["id"],))
        derived.append({"task_id": child["id"], "card_status": child["status"], "handoffs": handoffs,
                        "saved_copies": [json.loads(row[0]) for row in copies]})
    return derived
