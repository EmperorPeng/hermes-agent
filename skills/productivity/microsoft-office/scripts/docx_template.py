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
import json
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryFile
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZipFile

from docx import Document

from docx_common import iter_all_paragraphs, replace_in_paragraph

TOKEN_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")


def _open_template(path):
    if Path(path).suffix.lower() != ".dotx":
        return Document(path)
    # python-docx opens document main parts. Instantiate a local copy of the
    # template as a document, retaining relationships, styles and related parts.
    with ZipFile(path) as template, TemporaryFile() as document:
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


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Fill {{token}} placeholders in a .docx from JSON.")
    ap.add_argument("template", help="input DOCX or DOTX with {{tokens}}")
    ap.add_argument("values", help="JSON file of token -> value")
    ap.add_argument("output", help="output .docx path")
    ap.add_argument("--strict", action="store_true",
                    help="fail if any token remains unfilled")
    args = ap.parse_args()

    with open(args.values, encoding="utf-8") as f:
        values = json.load(f)

    if Path(args.template).suffix.lower() == ".dotx" and Path(args.output).suffix.lower() != ".docx":
        ap.error("Choose a .docx output for the instantiated DOTX template")
    doc = _open_template(args.template)
    filled = {}
    for para in iter_all_paragraphs(doc):
        # Normalize whitespace variants like {{ name }} first.
        for m in set(TOKEN_RE.findall(para.text)):
            if m in values:
                # Replace any spacing variant with canonical token, then fill.
                for variant in set(
                        t.group(0) for t in TOKEN_RE.finditer(para.text)
                        if t.group(1) == m):
                    n = replace_in_paragraph(para, variant, str(values[m]))
                    filled[m] = filled.get(m, 0) + n

    remaining = sorted({m for para in iter_all_paragraphs(doc)
                        for m in TOKEN_RE.findall(para.text)})
    doc.save(args.output)
    result = {"ok": True, "output": args.output, "filled": filled,
              "unfilled_tokens": remaining}
    if args.strict and remaining:
        result["ok"] = False
        print(json.dumps(result, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
