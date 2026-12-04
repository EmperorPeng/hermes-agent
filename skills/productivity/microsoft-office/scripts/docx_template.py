#!/usr/bin/env python3
# MIT License. Part of the Hermes docx skill.
"""Fill {{placeholder}} tokens in a DOCX or DOTX from a JSON mapping.

Tokens are replaced everywhere: body paragraphs, tables (including nested
tables), headers and footers. Run formatting is preserved; tokens split
across runs are handled.

Usage:
  docx_template.py template.docx values.json output.docx
  docx_template.py template.docx values.json output.docx --strict

values.json: {"name": "Ada", "date": "2026-01-01"}  fills {{name}}, {{date}}.
With --strict, exits 1 if any {{token}} remains unfilled after processing.
"""
from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryFile
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZipFile

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml.ns import qn
from docx.text.run import Run

from docx_common import authoring_input, iter_all_paragraphs, project_citation, replace_in_paragraph, save_authored_document

TOKEN_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")


def _open_template(path, inputs=None):
    source = path if inputs is None else io.BytesIO(authoring_input(path, "template", inputs))
    if Path(path).suffix.lower() != ".dotx":
        return Document(source)
    # python-docx opens document main parts. Instantiate a local copy of the
    # template as a document, retaining relationships, styles and related parts.
    with ZipFile(source) as template, TemporaryFile() as document:
        entries = template.infolist()
        if len({part.filename for part in entries}) != len(entries):
            raise ValueError("The template has duplicate package entries")
        if any(part.filename.lower().endswith("vbaproject.bin") or part.filename.lower().startswith("word/activex/")
               for part in entries):
            raise ValueError("Use a template without VBA or ActiveX components")
        type_part = template.getinfo("[Content_Types].xml")
        if type_part.file_size > 1024 * 1024:
            raise ValueError("Template content-type metadata exceeds 1 MiB")
        types = ElementTree.fromstring(template.read(type_part))
        template_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml"
        main = [item for item in types if item.get("ContentType") == template_type
                and item.tag == "{http://schemas.openxmlformats.org/package/2006/content-types}Override"]
        if len(main) != 1 or any("macroenabled" in item.get("ContentType", "").lower()
                                 or "vbaproject" in item.get("ContentType", "").lower() for item in types):
            raise ValueError("Select a macro-free Word DOTX template")
        main[0].set("ContentType", template_type.replace(".template.", ".document."))
        with ZipFile(document, "w", compression=ZIP_DEFLATED) as package:
            for part in entries:
                if part == type_part:
                    package.writestr(part.filename, ElementTree.tostring(types, encoding="utf-8"))
                else:
                    with template.open(part) as src, package.open(part.filename, "w") as dest:
                        shutil.copyfileobj(src, dest)
        document.seek(0)
        return Document(document)


def fill_content_controls(doc, values):
    """Fill explicitly named plain-text controls in the document and its linked header/footer parts."""
    if not isinstance(values, dict) or any(not key or not isinstance(value, str) for key, value in values.items()):
        raise ValueError("Supply a JSON object mapping Word control tags to text")
    counts = dict.fromkeys(values, 0)
    parts = [doc.part]
    parts.extend(rel.target_part for rel in doc.part.rels.values()
                 if not rel.is_external and rel.reltype in (RT.HEADER, RT.FOOTER))
    for part in dict.fromkeys(parts):
        for control in part.element.iter(qn("w:sdt")):
            props = control.find(qn("w:sdtPr"))
            tag = props.find(qn("w:tag")) if props is not None else None
            key = tag.get(qn("w:val")) if tag is not None else None
            if key not in values:
                continue
            text_type = props.find(qn("w:text"))
            containers = [control, *control.iterancestors(qn("w:sdt"))]
            properties = [node.find(qn("w:sdtPr")) for node in containers]
            locks = [node.find(qn("w:lock")) for node in properties if node is not None]
            if (text_type is None or any(node is not None and node.find(qn("w:dataBinding")) is not None
                                         for node in properties)
                    or any(lock is not None and lock.get(qn("w:val")) in ("contentLocked", "sdtContentLocked")
                           for lock in locks)):
                raise ValueError(f"Control {key!r} requires an editable, unbound plain-text field")
            value = values[key].replace("\r\n", "\n").replace("\r", "\n")
            if "\n" in value and text_type.get(qn("w:multiLine")) not in ("1", "true", "on"):
                raise ValueError(f"Control {key!r} accepts a single line")
            content = control.find(qn("w:sdtContent"))
            children = list(content) if content is not None else []
            if len(children) == 1 and children[0].tag == qn("w:p"):
                children = [node for node in children[0] if node.tag != qn("w:pPr")]
            allowed = {qn(name) for name in ("w:rPr", "w:t", "w:tab", "w:br", "w:cr")}
            if (not children or any(node.tag != qn("w:r") or any(child.tag not in allowed for child in node)
                                    for node in children)):
                raise ValueError(f"Control {key!r} contains structured content that needs editing in Word")
            for index, run in enumerate(children):
                Run(run, None).text = value if index == 0 else ""
            placeholder = props.find(qn("w:showingPlcHdr"))
            if placeholder is not None:
                props.remove(placeholder)
            counts[key] += 1
    missing = [key for key, count in counts.items() if count == 0]
    if missing:
        raise ValueError("The template is missing named controls: " + ", ".join(missing))
    return counts


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Fill {{token}} placeholders in a .docx from JSON.")
    ap.add_argument("template", help="input DOCX or DOTX with {{tokens}}")
    ap.add_argument("values", help="JSON file of token -> value")
    ap.add_argument("output", help="output .docx path")
    ap.add_argument("--authoring-receipt", action="store_true", help="Emit a JSON receipt with input and output hashes")
    ap.add_argument("--content-controls", help="JSON mapping of Word plain-text control tags to values")
    ap.add_argument("--project-citation", action="append", nargs=3, metavar=("TOKEN", "FILE", "SHA256"),
                    default=[], help="Fill a standalone body paragraph token from an approved citation attachment")
    ap.add_argument("--strict", action="store_true",
                    help="fail if any token remains unfilled")
    args = ap.parse_args()

    inputs = [] if args.authoring_receipt else None
    values = json.loads(authoring_input(args.values, "values", inputs).decode("utf-8"))

    if Path(args.template).suffix.lower() == ".dotx" and Path(args.output).suffix.lower() != ".docx":
        ap.error("Choose a .docx output for the instantiated DOTX template")
    doc = _open_template(args.template, inputs)
    filled = {}
    citation_paragraphs = {}
    if args.project_citation:
        slots = {}
        for para in iter_all_paragraphs(doc, include_headers_footers=False):
            if match := TOKEN_RE.fullmatch(para.text.strip()):
                slots.setdefault(match[1], []).append(para)
        for token, path, sha256 in args.project_citation:
            targets = slots.pop(token, [])
            if token in values or not targets:
                ap.error("Choose a standalone body token without a second replacement for the same name")
            quote, attribution = project_citation(path, sha256, inputs)
            for para in targets:
                citation_paragraphs[para._p] = (quote, attribution)
    for para in iter_all_paragraphs(doc):
        if para._p in citation_paragraphs:
            continue
        # Normalize whitespace variants like {{ name }} first.
        for m in set(TOKEN_RE.findall(para.text)):
            if m in values:
                # Replace any spacing variant with canonical token, then fill.
                for variant in set(
                        t.group(0) for t in TOKEN_RE.finditer(para.text)
                        if t.group(1) == m):
                    n = replace_in_paragraph(para, variant, str(values[m]))
                    filled[m] = filled.get(m, 0) + n

    remaining = sorted({m for para in iter_all_paragraphs(doc) if para._p not in citation_paragraphs
                        for m in TOKEN_RE.findall(para.text)})
    controls = None
    if args.content_controls:
        values = json.loads(authoring_input(args.content_controls, "controls", inputs).decode("utf-8"))
        controls = fill_content_controls(doc, values)
    for para in iter_all_paragraphs(doc, include_headers_footers=False):
        if para._p in citation_paragraphs:
            token = TOKEN_RE.fullmatch(para.text.strip())
            if token is None:
                raise ValueError("The selected citation placeholder changed while filling the template")
            quote, attribution = citation_paragraphs[para._p]
            para.clear().add_run(quote + "\n" + attribution)
            filled[token[1]] = filled.get(token[1], 0) + 1
    receipt = save_authored_document(doc, args.output, __file__, inputs)
    result = {"ok": True, "output": args.output, "filled": filled,
              "unfilled_tokens": remaining}
    if controls is not None:
        result["filled_controls"] = controls
    if args.strict and remaining:
        result["ok"] = False
        print(json.dumps(result, ensure_ascii=False))
        return 1
    print(json.dumps(receipt or result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
