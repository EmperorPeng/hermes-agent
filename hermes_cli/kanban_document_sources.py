"""Find local project files and capture the chosen revisions on a document plan."""

from contextlib import ExitStack
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import stat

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


def import_source(conn, task_id, directory, relative, author):
    root = _project_root(directory)
    relative = Path(relative)
    if (not relative.parts or relative.anchor or ".." in relative.parts
            or (os.name == "nt" and any(":" in part for part in relative.parts))):
        raise ValueError("Select a relative file inside the project directory")
    path = root / relative
    validate_attachment_name(path.name)
    uri = path.as_uri()
    if kb.redact_review_value(str(path)) != str(path) or kb.redact_review_value(uri) != uri:
        raise ValueError("The source location contains protected information")
    data = read_version_bytes(path)
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    validate_attachment_bytes(data, filename=path.name, mime=mime)
    digest = hashlib.sha256(data).hexdigest()
    with ExitStack() as files, kb.write_txn(conn):
        task = kb.get_task(conn, task_id)
        if not task or task.completion_contract != PLAN_CONTRACT or task.status in ("review", "done", "archived"):
            raise ValueError("Import source files on an open document plan before review")
        directory = _task_directory(conn, task_id)
        if directory.resolve() != directory:
            raise ValueError("The document plan attachment directory has been redirected")
        previous = conn.execute(
            "SELECT e.payload, a.id FROM task_events e JOIN task_attachments a ON a.task_id=e.task_id "
            "AND a.id=json_extract(e.payload,'$.attachment_id') WHERE e.task_id=? AND e.kind='document_source_imported' "
            "AND json_extract(e.payload,'$.uri')=? AND json_extract(e.payload,'$.sha256')=? ORDER BY e.id DESC LIMIT 1",
            (task_id, uri, digest),
        ).fetchone()
        if previous:
            try:
                version, size, _ = _attachment_version(conn, directory, previous["id"], output=False)
                if digest == version["sha256"] and size == len(data):
                    return json.loads(previous["payload"])
            except (OSError, ValueError):
                pass  # A missing or damaged board copy gets a new attachment ID.
        stored, stream = files.enter_context(kb.new_attachment_file(directory, kb._safe_attachment_name(path.name)))
        stream.write(data)
        stream.close()
        attachment_id = kb.add_attachment(conn, task_id, filename=stored.name, stored_path=str(stored),
                                          content_type=mime, size=len(data), uploaded_by=author)
        receipt = {"attachment_id": attachment_id, "uri": uri, "sha256": digest, "size": len(data)}
        kb._append_event(conn, task_id, "document_source_imported", receipt)
        return receipt
