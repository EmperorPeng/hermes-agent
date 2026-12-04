"""Pre-write checks for inbound attachment names and content."""

import codecs
import io
import ntpath
import re
import zipfile
import zlib
from dataclasses import dataclass
from xml.parsers import expat

from agent.file_safety import HOME_CREDENTIAL_FILES, is_project_env_basename
from agent.redact import redact_for_egress
from agent.redaction.transcript import is_transcript_secret_field, transcript_value


class AttachmentPrivacyError(ValueError):
    """The attachment cannot be retained. The exception never includes its name or bytes."""


_PRIVATE_KEY = re.compile(rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
_BINARY_CONTROL = re.compile(rb"[\x00-\x08\x0e-\x1f]")
_ZIP_EXTENSIONS = {
    ".zip", ".docx", ".docm", ".dotx", ".dotm", ".xlsx", ".xlsm", ".xltx", ".xltm",
    ".pptx", ".pptm", ".ppsx", ".ppsm", ".odt", ".ods", ".odp", ".epub",
}
_ZIP_MIMES = {"application/zip", "application/x-zip-compressed", "application/epub+zip"}


@dataclass
class _ArchiveBudget:
    # These limits bound inspection work across the entire upload, including nested archives.
    entries: int = 4096
    expanded: int = 64 * 1024 * 1024


class _ArchiveStream(io.BytesIO):
    """Bound the central directory read before ZipFile allocates one ZipInfo per entry."""

    def __init__(self, data: bytes):
        super().__init__(data)
        self.size = len(data)
        self.reading_directory = True

    def read(self, size=-1):
        if self.reading_directory:
            remaining = self.size - self.tell()
            if (remaining if size < 0 else min(size, remaining)) > 1024 * 1024:
                raise AttachmentPrivacyError("Archive directory exceeds inspection limit; file not retained")
        return super().read(size)


TEXT_ATTACHMENT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".log", ".json", ".jsonl", ".ndjson", ".xml",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env", ".properties", ".html", ".htm",
    ".css", ".scss", ".sass", ".less", ".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".sh", ".bash", ".zsh", ".fish", ".ps1", ".bat", ".c", ".h", ".cpp", ".cc", ".hpp", ".cs",
    ".java", ".kt", ".go", ".rs", ".rb", ".php", ".pl", ".lua", ".r", ".jl", ".swift", ".m",
    ".scala", ".clj", ".ex", ".exs", ".erl", ".sql", ".graphql", ".proto", ".tf", ".hcl",
    ".dockerfile", ".makefile", ".cmake", ".gradle", ".rst", ".tex", ".srt", ".vtt", ".diff",
    ".patch"}


def validate_attachment_name(filename: str) -> None:
    name = ntpath.basename(filename).strip().casefold()
    # A retained input can come from the generation of the document cache that predates this check.
    name = re.sub(r"^doc_[0-9a-f]{12}_", "", name)
    if (name in HOME_CREDENTIAL_FILES or is_project_env_basename(name)
            or name.endswith((".p12", ".pfx", ".kdbx"))
            or redact_for_egress(filename, urls=True, keep_phone_numbers=True) != filename):
        raise AttachmentPrivacyError("Attachment name identifies credential material; file not retained")


def validate_attachment_bytes(data: bytes, *, filename: str = "", mime: str = "") -> None:
    """Reject recognized credential material before publishing any bytes, including a temporary file."""
    _inspect_attachment(data, filename, mime, _ArchiveBudget(), depth=0)


def _inspect_attachment(data: bytes, filename: str, mime: str, budget: _ArchiveBudget, depth: int) -> None:
    validate_attachment_name(filename)
    ext = ntpath.splitext(filename)[1].casefold()
    mime = (mime or "").partition(";")[0].strip().lower()
    json_lines = ext in {".jsonl", ".ndjson"} or mime in {"application/x-ndjson", "application/jsonl"}
    text_expected = (ext in TEXT_ATTACHMENT_EXTENSIONS or mime.startswith("text/") or
                     mime.endswith(("+json", "+xml")) or mime in {"application/json", "application/xml"} or json_lines)
    if _PRIVATE_KEY.search(data):
        raise AttachmentPrivacyError("Private key material in attachment; file not retained")
    declared_zip = (ext in _ZIP_EXTENSIONS or mime in _ZIP_MIMES
                    or mime.startswith(("application/vnd.openxmlformats-officedocument.",
                                        "application/vnd.oasis.opendocument.")))
    with _ArchiveStream(data) as stream:
        if declared_zip or data.startswith((b"PK\x03\x04", b"PK\x05\x06")) or zipfile.is_zipfile(stream):
            _inspect_zip(stream, budget, depth)
            return
    xml_member = depth > 0 and ext in {".xml", ".rels"}
    if xml_member:
        _inspect_xml(data)
    encoding = "utf-8-sig"
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        encoding = "utf-32"
    elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = "utf-16"
    elif _BINARY_CONTROL.search(data[:8192]):
        if text_expected and not xml_member:
            raise AttachmentPrivacyError("Unsupported text encoding; file not retained")
        return
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError:
        if not text_expected and encoding == "utf-8-sig":
            return
        if encoding != "utf-8-sig":
            raise AttachmentPrivacyError("Invalid Unicode attachment; file not retained") from None
        try:
            text = data.decode("cp949")
        except UnicodeDecodeError:
            raise AttachmentPrivacyError("Unsupported text encoding; file not retained") from None
    if transcript_value(text) != text or (
        json_lines and any(transcript_value(line) != line for line in text.splitlines())
    ):
        raise AttachmentPrivacyError("Credentials detected in attachment; file not retained")


def _inspect_zip(stream: _ArchiveStream, budget: _ArchiveBudget, depth: int) -> None:
    if depth >= 4:
        raise AttachmentPrivacyError("Nested archive exceeds inspection limit; file not retained")
    try:
        with zipfile.ZipFile(stream) as archive:
            stream.reading_directory = False
            entries = archive.infolist()
            budget.entries -= len(entries)
            if budget.entries < 0 or sum(info.file_size for info in entries) > budget.expanded:
                raise AttachmentPrivacyError("Archive exceeds attachment inspection limit; file not retained")
            _inspect_comment(archive.comment)
            for info in entries:
                validate_attachment_name(info.orig_filename)
                _inspect_comment(info.comment)
                if info.flag_bits & 1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise AttachmentPrivacyError("Archive member cannot be inspected; file not retained")
                if info.file_size > budget.expanded:
                    raise AttachmentPrivacyError("Expanded attachments exceed inspection limit; file not retained")
                with archive.open(info) as member, io.BytesIO() as expanded:
                    while chunk := member.read(65536):
                        budget.expanded -= len(chunk)
                        if budget.expanded < 0:
                            raise AttachmentPrivacyError("Expanded attachments exceed inspection limit; file not retained")
                        expanded.write(chunk)
                    if expanded.tell() != info.file_size:
                        raise AttachmentPrivacyError("Incomplete archive member; file not retained")
                    if not info.is_dir() or expanded.tell():
                        _inspect_attachment(expanded.getvalue(), info.filename, "", budget, depth + 1)
    except (zipfile.BadZipFile, EOFError, UnicodeError, zlib.error, NotImplementedError, OSError):
        raise AttachmentPrivacyError("Unreadable archive; file not retained") from None


def _inspect_comment(comment: bytes) -> None:
    if comment:
        try:
            text = comment.decode("utf-8")
        except UnicodeDecodeError:
            text = comment.decode("cp437")
        if transcript_value(text) != text:
            raise AttachmentPrivacyError("Credentials detected in archive comment; file not retained")


def _inspect_xml(data: bytes) -> None:
    """Check decoded XML text, including credentials divided across Office formatting runs."""
    parser = expat.ParserCreate(namespace_separator="}")
    parser.buffer_text = True
    preserve_spaces = []
    sensitive_depth = 0
    visible = io.StringIO()
    metadata = io.StringIO()

    def reject_secret():
        raise AttachmentPrivacyError("Credentials detected in document XML; file not retained")

    def start(tag, attrs):
        nonlocal sensitive_depth
        name = tag.rsplit("}", 1)[-1]
        if len(preserve_spaces) >= 256:
            raise AttachmentPrivacyError("Document XML exceeds nesting limit; file not retained")
        preserve_spaces.append(name == "t" or tag in {
            "urn:oasis:names:tc:opendocument:xmlns:text:1.0}p",
            "urn:oasis:names:tc:opendocument:xmlns:text:1.0}span",
        })
        if sensitive_depth or is_transcript_secret_field(name):
            sensitive_depth += 1
        for key, value in attrs.items():
            if value and (sensitive_depth or is_transcript_secret_field(key.rsplit("}", 1)[-1])):
                reject_secret()
            metadata.write(value)
            metadata.write("\n")
        if name in {"s", "tab", "br", "line-break"}:
            visible.write(" ")

    def characters(value):
        # XML indentation between formatting runs is not part of the displayed word.
        if value.strip():
            if sensitive_depth:
                reject_secret()
            visible.write(value)
        elif preserve_spaces and preserve_spaces[-1]:
            visible.write(value)

    def end(tag):
        nonlocal sensitive_depth
        if sensitive_depth:
            sensitive_depth -= 1
        preserve_spaces.pop()
        if tag.rsplit("}", 1)[-1] in {"p", "c", "si", "table-cell", "row"}:
            visible.write("\n")

    def reject_doctype(*_):
        raise AttachmentPrivacyError("Document XML with a DTD cannot be inspected; file not retained")

    parser.StartDoctypeDeclHandler = reject_doctype
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = characters
    try:
        parser.Parse(data, True)
    except AttachmentPrivacyError:
        raise
    except (expat.ExpatError, LookupError, ValueError):
        raise AttachmentPrivacyError("Unreadable document XML; file not retained") from None
    for stream in (visible, metadata):
        value = stream.getvalue()
        if transcript_value(value) != value:
            reject_secret()
