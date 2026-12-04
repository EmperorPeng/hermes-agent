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
                  versioned: bool = False, approval_event: int | None = None, tenant: str | None = None) -> dict:
    if bool(directory) == project_route:
        raise ValueError("Choose either an existing directory or --project-route")
    with kb.write_txn(conn):
        row, binding, metadata = _approved_review(conn, task_id, CONTRACT)
        filing = metadata["document_versions"].get("filing")
        expected = metadata["document_versions"]["output"]
        if approval_event is not None:
            if (not project_route or row["tenant"] != tenant or approval_event != binding["approval_event_id"]):
                raise ValueError("Select the signed project publication for this tenant and approval event")
            publication = metadata["document_versions"].get("project_publication")
            if not publication or not row["handoff_digest"]:
                raise ValueError("This approval has no bound project publication handoff")
            versioned = publication["mode"] == "versioned"
        if project_route:
            from hermes_cli.kanban_document_filing import project_directory
            folder = project_directory(filing, row["tenant"])
        else:
            folder = Path(directory).expanduser().resolve(strict=True)
            if not folder.is_dir():
                raise ValueError("Choose an existing project directory")
        path = folder / _published_filename(expected, binding["review_event_id"], versioned)
        uri = path.as_uri()
        existing = conn.execute(
            "SELECT id,payload FROM task_events WHERE task_id=? AND kind='document_saved' "
            "AND json_extract(payload,'$.approval_event_id')=? AND json_extract(payload,'$.uri')=?",
            (task_id, binding["approval_event_id"], uri),
        ).fetchone()
        if approval_event is not None:
            name = publication["filename"]
            if versioned:
                name = name.replace("{review_event_id}", str(binding["review_event_id"]))
            if (folder.as_uri() != publication["directory_uri"] or publication["output_sha256"] != expected["sha256"]
                    or name != path.name):
                raise ValueError("The current destination differs from the signed publication")
            if existing:
                # A replay returns its receipt even if the operator later moved or deleted the copy.
                return {**json.loads(existing[1]), "save_event_id": existing[0]}
        if citations := metadata["document_versions"].get("project_citations"):
            from hermes_cli.kanban_document_citations import citation_status
            if any(citation_status(conn, item, filing) != "match" for item in citations):
                raise ValueError("Review the changed or unavailable project citation before publishing the DOCX")
        current, size, data = _attachment_version(conn, _task_directory(conn, task_id),
                                                  expected["attachment_id"], output=True)
        if current != expected or size != expected["size"]:
            raise ValueError("The saved DOCX differs from the output in the signed review")
        _publish(path, data)
        if existing:
            return {**json.loads(existing[1]), "save_event_id": existing[0]}
        receipt = {**binding, "output": expected, "uri": uri, "path_style": "windows" if os.name == "nt" else "posix"}
        if versioned:
            receipt.update(version_kind="final", published_filename=path.name)
        if filing:
            receipt["filing"] = filing
        kb._append_event(conn, task_id, "document_saved", receipt)
        return {**receipt, "save_event_id": conn.execute("SELECT last_insert_rowid()").fetchone()[0]}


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
    return _inspect_copy(output, path)


def receipt_review_event(conn, task_id, save_event, review_event):
    row = conn.execute("SELECT json_extract(payload,'$.review_event_id') FROM task_events "
                       "WHERE id=? AND task_id=? AND kind='document_saved'", (save_event, task_id)).fetchone()
    if not row or type(row[0]) is not int or (review_event is not None and row[0] != review_event):
        raise ValueError("Choose a save event recorded for this card and review")
    return row[0]


def reopen_receipt(review, event_id):
    from urllib.parse import urlsplit
    from urllib.request import url2pathname

    receipt = next((r for r in review["saved_copies"] if r["save_event_id"] == event_id), None)
    output = next((e["expected"] for e in review["files"] if e["role"] == "output"), None)
    if (not receipt or not output or not review["approval_event_id"] or receipt["output"] != output
            or receipt["approval_event_id"] != review["approval_event_id"]
            or receipt["task_id"] != review["task_id"] or receipt["review_event_id"] != review["review_event_id"]):
        raise ValueError("The save event does not identify the signed output of this review")
    uri = receipt["uri"]
    try:
        parts = urlsplit(uri)
        path_style = "windows" if os.name == "nt" else "posix"
        if receipt.get("path_style", path_style) != path_style:
            raise ValueError("Open the receipt on a host that supports its recorded path format")
        if parts.scheme != "file" or parts.query or parts.fragment or (parts.netloc and os.name != "nt"):
            raise ValueError("The recorded URI is not a file location for this host")
        # Windows records local drives and UNC shares differently in file URIs.
        raw = ("//" + parts.netloc if parts.netloc else "") + parts.path
        path = Path(url2pathname(raw))
        expected = _published_filename(output, review["review_event_id"], receipt.get("version_kind") == "final")
        if not path.is_absolute() or path.as_uri() != uri or path.name != expected or ".." in path.parts:
            raise ValueError("The recorded file location does not identify the published DOCX on this host")
    except (OSError, UnicodeError, ValueError) as exc:
        return {"status": "unavailable", "uri": uri, "error": str(exc)}
    return _inspect_copy(output, path)


def _inspect_copy(output, path):
    uri = path.as_uri()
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
