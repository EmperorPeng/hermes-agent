"""Publish the approved DOCX to an existing project directory and record the saved version."""

import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_document_review import CONTRACT, _approved_review, _attachment_version, _task_directory


def _matches(path: Path, data: bytes) -> bool:
    if path.is_symlink() or path.resolve(strict=True) != path:
        return False
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        return (stat.S_ISREG(info.st_mode) and info.st_size == len(data)
                and stream.read(len(data) + 1) == data and os.path.samestat(info, path.stat())
                and path.resolve(strict=True) == path)


def _publish(path: Path, data: bytes) -> None:
    try:
        if _matches(path, data):
            return
        raise ValueError(f"A different file already exists at {path}")
    except FileNotFoundError:
        pass
    staged = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".hermes-doc-", delete=False) as stream:
            staged = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            if os.name == "nt":
                os.rename(staged, path)  # Windows refuses an existing destination.
            else:
                os.link(staged, path)  # Publish the complete file without replacing a racing writer.
        except FileExistsError:
            pass
        if not _matches(path, data):
            raise ValueError(f"The saved file differs from the approved DOCX at {path}")
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def save_document(conn, task_id: str, directory: str) -> dict:
    folder = Path(directory).expanduser().resolve(strict=True)
    if not folder.is_dir():
        raise ValueError("Choose an existing project directory")
    with kb.write_txn(conn):
        _, binding, metadata = _approved_review(conn, task_id, CONTRACT)
        expected = metadata["document_versions"]["output"]
        current, size, data = _attachment_version(conn, _task_directory(conn, task_id),
                                                  expected["attachment_id"], output=True)
        if current != expected or size != expected["size"]:
            raise ValueError("The saved DOCX differs from the output in the signed review")
        path = folder / expected["filename"]
        _publish(path, data)
        uri = path.as_uri()
        existing = conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='document_saved' "
            "AND json_extract(payload,'$.approval_event_id')=? AND json_extract(payload,'$.uri')=?",
            (task_id, binding["approval_event_id"], uri),
        ).fetchone()
        if existing:
            return json.loads(existing[0])
        receipt = {**binding, "output": expected, "uri": uri}
        kb._append_event(conn, task_id, "document_saved", receipt)
        return receipt
