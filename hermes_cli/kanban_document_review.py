"""Reopen the saved DOCX and bind a document handoff to its board attachment versions."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import sqlite3
import stat
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile


CONTRACT = "document-docx"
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


def document_versions(conn: sqlite3.Connection, task_id: str, metadata: dict) -> dict:
    from hermes_cli import kanban_db as kb

    spec = metadata.get("document") if isinstance(metadata, dict) else None
    if not isinstance(spec, dict):
        raise ValueError("A document review requires metadata.document with output and source attachment IDs")
    output = spec.get("output_attachment_id")
    sources = spec.get("source_attachment_ids")
    template = spec.get("template_attachment_id")
    if not isinstance(sources, list) or not sources:
        raise ValueError("Supply at least one source attachment ID")
    ids = [output, *sources, *([template] if template is not None else [])]
    if any(type(i) is not int or i < 1 for i in ids) or output in sources or template == output:
        raise ValueError("Expected positive attachment IDs and a separate output document")
    db = next(row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main")
    if not db or Path(db).resolve() != kb.kanban_db_path().resolve() or Path(task_id).name != task_id or task_id in (".", ".."):
        raise ValueError("Unable to locate the attachment directory for this board and task")
    directory = kb.attachments_root().resolve() / task_id
    versions = {}
    for attachment_id in dict.fromkeys(ids):
        row = kb.get_attachment(conn, attachment_id)
        if not row or row.task_id != task_id:
            raise ValueError(f"Attachment {attachment_id} is not on this card")
        path = Path(row.stored_path)
        if path.parent != directory or path.name != row.filename or path.resolve(strict=True) != path:
            raise ValueError(f"Attachment {attachment_id} is outside its task directory")
        if attachment_id == output and path.suffix.lower() != ".docx":
            raise ValueError("The output attachment must be a DOCX file")
        size = row.size
        if not 0 <= size <= kb.KANBAN_ATTACHMENT_MAX_BYTES:
            raise ValueError(f"Invalid stored size for attachment {attachment_id}")
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) |
                               getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)), "rb") as stream:
            initial = os.fstat(stream.fileno())
            if not stat.S_ISREG(initial.st_mode) or initial.st_size != size:
                raise ValueError(f"Attachment {attachment_id} is missing or its size changed")
            data = stream.read(size + 1)
            final = os.fstat(stream.fileno())
            if (len(data) != size or initial.st_mtime_ns != final.st_mtime_ns or
                    not os.path.samestat(final, path.stat()) or path.resolve(strict=True) != path):
                raise ValueError(f"Attachment {attachment_id} changed while it was read")
        if attachment_id == output:
            _read_docx(data)
        versions[attachment_id] = {"attachment_id": attachment_id, "filename": row.filename,
                                   "size": size, "sha256": hashlib.sha256(data).hexdigest()}
    return {"output": versions[output], "sources": [versions[i] for i in sources],
            "template": versions.get(template)}
