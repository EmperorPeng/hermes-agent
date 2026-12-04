"""Pre-write checks for inbound attachment names and content."""

import codecs
import ntpath
import re

from agent.file_safety import HOME_CREDENTIAL_FILES, is_project_env_basename
from agent.redact import redact_for_egress
from agent.redaction.transcript import transcript_value


class AttachmentPrivacyError(ValueError):
    """The attachment cannot be retained. The exception never includes its name or bytes."""


_PRIVATE_KEY = re.compile(rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
_BINARY_CONTROL = re.compile(rb"[\x00-\x08\x0e-\x1f]")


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
    validate_attachment_name(filename)
    ext = ntpath.splitext(filename)[1].casefold()
    mime = (mime or "").partition(";")[0].strip().lower()
    json_lines = ext in {".jsonl", ".ndjson"} or mime in {"application/x-ndjson", "application/jsonl"}
    text_expected = (ext in TEXT_ATTACHMENT_EXTENSIONS or mime.startswith("text/") or
                     mime.endswith(("+json", "+xml")) or mime in {"application/json", "application/xml"} or json_lines)
    if _PRIVATE_KEY.search(data):
        raise AttachmentPrivacyError("Private key material in attachment; file not retained")
    encoding = "utf-8-sig"
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        encoding = "utf-32"
    elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = "utf-16"
    elif _BINARY_CONTROL.search(data[:8192]):
        if text_expected:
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
