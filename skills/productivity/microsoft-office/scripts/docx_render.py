#!/usr/bin/env python3
"""Export a specific DOCX revision to PDF and render every page for visual inspection."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile


_WORD_EXPORT = """
$ErrorActionPreference = 'Stop'
$word = $null
$doc = $null
try {
    $word = New-Object -ComObject Word.Application
    $word.Visible = $false
    $word.DisplayAlerts = 0
    $word.AutomationSecurity = 3
    $doc = $word.Documents.Open($env:HERMES_RENDER_DOCX, $false, $true, $false)
    $doc.ExportAsFixedFormat($env:HERMES_RENDER_PDF, 17)
    [Console]::WriteLine($word.Version)
} finally {
    try { if ($doc) { $doc.Close(0) } } finally { if ($word) { $word.Quit(0) } }
}
"""


def _export(source, pdf, engine, tmp):
    if engine == "word":
        if os.name != "nt":
            raise ValueError("The Word renderer requires native Windows and installed Microsoft Word")
        command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _WORD_EXPORT]
        env = {**os.environ, "HERMES_RENDER_DOCX": str(source), "HERMES_RENDER_PDF": str(pdf)}
        proc = subprocess.run(command, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              creationflags=subprocess.CREATE_NO_WINDOW, timeout=180, check=True)
        return proc.stdout.decode("ascii", errors="replace").strip()
    office = shutil.which("soffice.com" if os.name == "nt" else "soffice") or shutil.which("soffice")
    if not office:
        raise ValueError("LibreOffice Writer must be installed for the libreoffice renderer")
    profile = "-env:UserInstallation=" + (tmp / "profile").as_uri()
    subprocess.run([office, profile, "--headless", "--convert-to", "pdf:writer_pdf_Export",
                    "--outdir", str(pdf.parent), str(source)], stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180, check=True)
    version = subprocess.run([office, profile, "--version"], capture_output=True, timeout=20, check=True)
    return version.stdout.decode("utf-8", errors="replace").strip()


def _check_package(source):
    with ZipFile(source) as package:
        part = package.getinfo("[Content_Types].xml")
        if part.file_size > 1024 * 1024:
            raise ValueError("Document type metadata exceeds the render limit")
        types = {entry.get("ContentType", "") for entry in ElementTree.fromstring(package.read(part))}
        if ("application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml" not in types
                or any("macroenabled" in item.lower() for item in types)):
            raise ValueError("Rendering requires a macro-free DOCX")
        for part in package.infolist():
            name = part.filename.lower()
            if name.endswith("vbaproject.bin") or name.startswith("word/activex/"):
                raise ValueError("The document contains VBA or ActiveX content")
            if name.endswith(".rels"):
                if part.file_size > 1024 * 1024:
                    raise ValueError("Document relationship metadata exceeds the render limit")
                for rel in ElementTree.fromstring(package.read(part)):
                    if rel.get("TargetMode") == "External" and not rel.get("Type", "").endswith("/hyperlink"):
                        raise ValueError("Embed externally linked resources before rendering the document")


def render(path, outdir, engine, expected_hash):
    import pypdfium2 as pdfium

    if path.suffix.lower() != ".docx":
        raise ValueError("Select a DOCX file")
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if expected_hash and expected_hash.lower() != digest:
        raise ValueError("The DOCX differs from the selected review revision")
    # Each call owns its directory, including when two reviewers render the same file.
    outdir.mkdir(parents=True, exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="docx-review-", dir=outdir.resolve()))
    try:
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp).resolve()
            source = tmp / "preview.docx"
            source.write_bytes(data)
            _check_package(source)
            pdf = output / "preview.pdf"
            engine_version = _export(source, pdf, engine, tmp)
        pages = []
        document = pdfium.PdfDocument(str(pdf))
        try:
            if not len(document):
                raise ValueError("The exported PDF contains no pages")
            for index in range(len(document)):
                page = document[index]
                try:
                    scale = min(2.0, 1800 / max(page.get_size()))
                    bitmap = page.render(scale=scale)
                    try:
                        target = output / f"page-{index + 1:04}.png"
                        bitmap.to_pil().save(target)
                        pages.append(str(target))
                    finally:
                        bitmap.close()
                finally:
                    page.close()
        finally:
            document.close()
        receipt = {"engine": engine, "engine_version": engine_version, "output_sha256": digest,
                   "pdf_sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(), "page_count": len(pages)}
        receipt_path = output / "render.json"
        receipt_path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
        return {**receipt, "receipt": str(receipt_path), "pdf": str(pdf), "pages": pages}
    except BaseException:
        shutil.rmtree(output)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("docx", type=Path)
    parser.add_argument("--engine", choices=("word", "libreoffice"), required=True)
    parser.add_argument("--outdir", type=Path, default=Path("render"))
    parser.add_argument("--sha256", help="Require this reviewed DOCX SHA-256")
    args = parser.parse_args()
    try:
        result = render(args.docx, args.outdir, args.engine, args.sha256)
    except (ImportError, OSError, ValueError, KeyError, BadZipFile, ElementTree.ParseError, subprocess.SubprocessError) as exc:
        print(json.dumps({"rendered": False, "error": str(exc)}))
        return 1
    print(json.dumps({"rendered": True, **result}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
