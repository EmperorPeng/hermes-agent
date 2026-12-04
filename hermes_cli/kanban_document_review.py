"""Reopen the saved DOCX and bind a document handoff to its board attachment versions."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile


CONTRACT = "document-docx"
PLAN_CONTRACT = "document-plan"
DOCUMENT_CONTRACTS = (PLAN_CONTRACT, CONTRACT)
_WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_STRICT_WORD = "{http://purl.oclc.org/ooxml/wordprocessingml/main}"


def _read_docx(data: bytes) -> None:
    """Check the Word main part and body. Visual layout is a separate review."""
    from hermes_cli.kanban_db import KANBAN_ATTACHMENT_MAX_BYTES

    try:
        with ZipFile(io.BytesIO(data)) as package:
            def xml(name: str):
                part = package.getinfo(name)
                if part.file_size > KANBAN_ATTACHMENT_MAX_BYTES or package.namelist().count(name) != 1:
                    raise ValueError(f"Invalid DOCX part {name}")
                return ElementTree.fromstring(package.read(part))

            # Follow the package relationship so a stray word/document.xml cannot pass
            # for the main part. Office permits an alternate name for that part.
            rels = xml("_rels/.rels")
            office_types = {
                "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument",
                "http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument",
            }
            targets = [rel.get("Target", "").removeprefix("/") for rel in
                       rels.findall("{http://schemas.openxmlformats.org/package/2006/relationships}Relationship")
                       if rel.get("Type") in office_types and rel.get("TargetMode", "Internal") == "Internal"]
            if len(targets) != 1 or not targets[0]:
                raise ValueError("DOCX has no unique internal Word document")
            main = targets[0]
            types = xml("[Content_Types].xml")
            if not any(item.get("PartName") == "/" + main and item.get("ContentType") ==
                       "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
                       for item in types.findall("{http://schemas.openxmlformats.org/package/2006/content-types}Override")):
                raise ValueError("Attachment is not a DOCX document")
            doc = xml(main)
            if not any(doc.tag == ns + "document" and doc.find(ns + "body") is not None
                       for ns in (_WORD, _STRICT_WORD)):
                raise ValueError("DOCX has no Word document body")
    except (BadZipFile, KeyError, ElementTree.ParseError, RuntimeError, OSError) as exc:
        raise ValueError("The saved Word document could not be reopened") from exc


def _task_directory(conn, task_id):
    from hermes_cli import kanban_db as kb
    db = next(row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main")
    if (not db or Path(db).resolve() != kb.kanban_db_path().resolve()
            or Path(task_id).name != task_id or task_id in (".", "..")):
        raise ValueError("Unable to locate the attachment directory for this board and task")
    return kb.attachments_root().resolve() / task_id


def _attachment_version(conn, directory, attachment_id, *, output):
    from hermes_cli import kanban_db as kb

    row = kb.get_attachment(conn, attachment_id)
    if not row or row.task_id != directory.name:
        raise ValueError(f"Attachment {attachment_id} is not on this card")
    path = Path(row.stored_path)
    if path.parent != directory or path.name != row.filename or path.resolve(strict=True) != path:
        raise ValueError(f"Attachment {attachment_id} is outside its task directory")
    if output and path.suffix.lower() != ".docx":
        raise ValueError("The output attachment must be a DOCX file")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        initial = os.fstat(stream.fileno())
        size = initial.st_size
        if not stat.S_ISREG(initial.st_mode) or not 0 <= size <= kb.KANBAN_ATTACHMENT_MAX_BYTES:
            raise ValueError(f"Attachment {attachment_id} is not a supported regular file")
        data = stream.read(size + 1)
        final = os.fstat(stream.fileno())
        if (len(data) != size or initial.st_mtime_ns != final.st_mtime_ns or
                not os.path.samestat(final, path.stat()) or path.resolve(strict=True) != path):
            raise ValueError(f"Attachment {attachment_id} changed while it was read")
    if output:
        _read_docx(data)
    return {"attachment_id": attachment_id, "filename": row.filename, "size": size,
            "sha256": hashlib.sha256(data).hexdigest()}, row.size


def document_versions(conn: sqlite3.Connection, task_id: str, metadata: dict, contract: str) -> dict:
    spec = metadata.get("document") if isinstance(metadata, dict) else None
    if not isinstance(spec, dict):
        raise ValueError("A document review requires metadata.document with attachment IDs")
    output = spec.get("output_attachment_id")
    sources = spec.get("source_attachment_ids")
    template = spec.get("template_attachment_id")
    if not isinstance(sources, list) or not sources:
        raise ValueError("Supply at least one source attachment ID")
    if contract == PLAN_CONTRACT and output is not None:
        raise ValueError("A production plan identifies inputs before the output is produced")
    ids = [*sources, *([template] if template is not None else [])]
    if contract == CONTRACT:
        ids.append(output)
    if any(type(i) is not int or i < 1 for i in ids) or output is not None and (output in sources or template == output):
        raise ValueError("Expected positive attachment IDs and a separate output document")
    directory = _task_directory(conn, task_id)
    versions = {}
    for attachment_id in dict.fromkeys(ids):
        version, stored_size = _attachment_version(conn, directory, attachment_id, output=attachment_id == output)
        if version["size"] != stored_size:
            raise ValueError(f"Size differs from the stored attachment record for {attachment_id}")
        versions[attachment_id] = version
    return {"output": versions.get(output), "sources": [versions[i] for i in sources],
            "template": versions.get(template)}


def document_status(conn, task_id: str, review_event: int | None = None) -> dict:
    """Compare one submitted review's files with the saved copies, independently of card status."""
    card = conn.execute("SELECT status, completion_contract FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not card or card["completion_contract"] not in DOCUMENT_CONTRACTS:
        raise ValueError("Expected a document plan or DOCX card on this board")
    review = conn.execute(
        "SELECT e.id, e.run_id, r.metadata FROM task_events e JOIN task_runs r "
        "ON r.task_id=e.task_id AND r.id=e.run_id WHERE e.task_id=? AND e.kind='review_requested' "
        "AND (? IS NULL OR e.id=?) ORDER BY e.id DESC LIMIT 1", (task_id, review_event, review_event),
    ).fetchone()
    if not review:
        raise ValueError("No matching submitted document review")
    versions = json.loads(review["metadata"])["document_versions"]
    approval = conn.execute(
        "SELECT id FROM task_events WHERE task_id=? AND run_id=? AND kind='operator_completion_approved' "
        "AND json_extract(payload,'$.review_event')=? ORDER BY id DESC LIMIT 1",
        (task_id, review["run_id"], review["id"]),
    ).fetchone()
    directory = _task_directory(conn, task_id)
    files = []
    roles = [("source", source) for source in versions["sources"]]
    if versions["output"]:
        roles.insert(0, ("output", versions["output"]))
    if versions["template"]:
        roles.append(("template", versions["template"]))
    for role, expected in roles:
        entry = {"role": role, "expected": expected}
        try:
            observed, size = _attachment_version(conn, directory, expected["attachment_id"], output=role == "output")
            entry.update(observed=observed, status="match" if expected == observed and size == observed["size"] else "changed")
        except (ValueError, OSError) as exc:
            entry.update(status="unavailable", error=str(exc))
        files.append(entry)
    return {"task_id": task_id, "card_status": card["status"], "review_event_id": review["id"],
            "review_run_id": review["run_id"], "approval_event_id": approval[0] if approval else None,
            "files_match": all(entry["status"] == "match" for entry in files), "files": files}
