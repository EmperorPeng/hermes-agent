"""Publish the approved DOCX to an existing project directory and record the saved version."""

import hashlib
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_document_review import (
    CONTRACT, _approved_review, _attachment_version, _read_docx, _task_directory, read_version_bytes,
)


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


def _published_filename(output, review_event_id, versioned):
    if versioned:
        return f"final-r{review_event_id}-{output['sha256']}.docx"
    return output["filename"]


def save_document(conn, task_id: str, directory: str | None, *, project_route: bool = False,
                  versioned: bool = False) -> dict:
    if bool(directory) == project_route:
        raise ValueError("Choose either an existing directory or --project-route")
    with kb.write_txn(conn):
        row, binding, metadata = _approved_review(conn, task_id, CONTRACT)
        filing = metadata["document_versions"].get("filing")
        if project_route:
            from hermes_cli.kanban_document_filing import project_directory
            folder = project_directory(filing, row["tenant"])
        else:
            folder = Path(directory).expanduser().resolve(strict=True)
            if not folder.is_dir():
                raise ValueError("Choose an existing project directory")
        expected = metadata["document_versions"]["output"]
        current, size, data = _attachment_version(conn, _task_directory(conn, task_id),
                                                  expected["attachment_id"], output=True)
        if current != expected or size != expected["size"]:
            raise ValueError("The saved DOCX differs from the output in the signed review")
        path = folder / _published_filename(expected, binding["review_event_id"], versioned)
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
        if versioned:
            receipt.update(version_kind="final", published_filename=path.name)
        if filing:
            receipt["filing"] = filing
        kb._append_event(conn, task_id, "document_saved", receipt)
        return receipt


def reopen_project_copy(review: dict, directory: str, *, versioned: bool = False) -> dict:
    """Compare a project copy to its signed handoff, without restoring or replacing the file."""
    output = next((item["expected"] for item in review["files"] if item["role"] == "output"), None)
    if not output:
        raise ValueError("Choose a DOCX production review to inspect its project copy")
    if not review["approval_event_id"]:
        return {"status": "awaiting_approval"}
    filename = output["filename"]
    if Path(filename).name != filename or Path(filename).suffix.lower() != ".docx":
        raise ValueError("The reviewed output does not identify a DOCX filename")
    try:
        path = (Path(directory).expanduser().resolve()
                / _published_filename(output, review["review_event_id"], versioned))
    except (OSError, RuntimeError, ValueError) as exc:
        return {"status": "unavailable", "error": str(exc)}
    uri = path.as_uri()
    receipt = next((item for item in review["saved_copies"] if item["uri"] == uri
                    and item["approval_event_id"] == review["approval_event_id"]
                    and item["output"] == output), None)
    if receipt is None:
        return {"status": "not_saved", "uri": uri}
    result = {"uri": uri, "expected_sha256": output["sha256"], "expected_size": output["size"]}
    try:
        if path.is_symlink():
            raise ValueError("The project copy was replaced by a symbolic link")
        data = read_version_bytes(path)
        result.update(observed_sha256=hashlib.sha256(data).hexdigest(), observed_size=len(data))
        if result["observed_sha256"] != output["sha256"] or len(data) != output["size"]:
            return {**result, "status": "changed"}
        _read_docx(data)
    except FileNotFoundError:
        return {**result, "status": "missing"}
    except (OSError, RuntimeError, ValueError) as exc:
        return {**result, "status": "unavailable", "error": str(exc)}
    return {**result, "status": "match"}
