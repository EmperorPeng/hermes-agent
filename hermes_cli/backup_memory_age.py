"""Carry observed first-write days alongside the exact encrypted file snapshot."""

import hashlib
import json
from zipfile import ZIP_DEFLATED, ZipInfo

from hermes_cli.backup_selection import MEMORY_DATES_MEMBER
from tools import memory_age, memory_retention
from tools.memory_tool_store import MemoryStore


_TARGETS = {"memories/" + name: target for name, target in memory_retention._FILES.items()}
_FORMAT = "hermes-memory-first-writes-v1"
_MAX_METADATA = 64 * 1024 * 1024


def _entries(data):
    return MemoryStore._parse_entries(data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n"))


def write_dated_members(archive, files, home):
    """Return files still to archive. Only the canonical built-in paths own age evidence."""
    remaining = []
    snapshots = {}
    for path, rel in files:
        name = rel.as_posix()
        target = _TARGETS.get(name)
        if target is None:
            remaining.append((path, rel))
            continue
        with MemoryStore._file_lock(path):
            try:
                memory_age.age_path(home, target).stat()
            except FileNotFoundError:
                archive.write(path, name)
                continue
            data = path.read_bytes()
            dates = memory_age.known_dates(home, target, _entries(data))
            archive.writestr(ZipInfo.from_file(path, name), data, compress_type=ZIP_DEFLATED)
            if dates:
                snapshots[name] = {"sha256": hashlib.sha256(data).hexdigest(), "dates": dates}
    if snapshots:
        payload = json.dumps({"format": _FORMAT, "files": snapshots}, separators=(",", ":")).encode("ascii")
        if len(payload) > _MAX_METADATA:
            raise ValueError("First-write metadata exceeds the 64 MiB recovery limit")
        archive.writestr(MEMORY_DATES_MEMBER, payload)
    return remaining


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field in memory first-write metadata")
    return result


def read_dated_members(archive):
    """Validate every bound member before any profile content is published."""
    if archive.getinfo(MEMORY_DATES_MEMBER).file_size > _MAX_METADATA:
        raise ValueError("First-write metadata exceeds the 64 MiB recovery limit")
    try:
        data = json.loads(archive.read(MEMORY_DATES_MEMBER), object_pairs_hook=_unique_fields)
    except RecursionError as exc:
        raise ValueError("Invalid memory first-write metadata") from exc
    if not isinstance(data, dict) or set(data) != {"format", "files"} or data["format"] != _FORMAT:
        raise ValueError("Unknown memory first-write format")
    files = data["files"]
    if not isinstance(files, dict) or not files or files.keys() - _TARGETS.keys():
        raise ValueError("Invalid memory first-write targets")
    for name, snapshot in files.items():
        if (name not in archive.namelist() or not isinstance(snapshot, dict)
                or set(snapshot) != {"sha256", "dates"}):
            raise ValueError("Missing or invalid memory file for first-write recovery")
        if not memory_age.validate_dates(snapshot["dates"]):
            raise ValueError("Empty first-write date table")
        with archive.open(name) as source:
            actual = hashlib.file_digest(source, "sha256").hexdigest()
        if actual != snapshot["sha256"]:
            raise ValueError("First-write metadata belongs to a different memory snapshot")
    return files
