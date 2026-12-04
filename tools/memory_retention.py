"""Profile-local restore evidence for curated MEMORY.md and USER.md entries."""

import hashlib
import json
import os
import re
from contextlib import ExitStack, contextmanager
from pathlib import Path

from hermes_constants import get_default_hermes_root, hermes_home_key
from hermes_cli.home_data_layout import ADELE_RUNTIME_DIR
from utils import atomic_write_text

_FILES = {"MEMORY.md": "memory", "USER.md": "user"}


def _ledger_path(home: Path, target: str) -> Path:
    profile = hashlib.sha256(hermes_home_key(home).encode("utf-8")).hexdigest()
    return get_default_hermes_root(home=home) / ADELE_RUNTIME_DIR / "memory-retention" / profile / f"{target}.json"


def _fingerprint(target, entry):
    return hashlib.sha256((target + "\0" + entry).encode("utf-8")).hexdigest()


def _has_ledger(home, target):
    try:
        _ledger_path(home, target).stat()
    except FileNotFoundError:
        return False
    return True


def export_fingerprints(home):
    from tools.memory_tool_store import MemoryStore

    result = {}
    for filename, target in _FILES.items():
        if not _has_ledger(home, target):
            continue
        live = home / "memories" / filename
        with MemoryStore._file_lock(live):
            raw, readable = MemoryStore._read_raw_checked(live)
            if not readable:
                raise OSError("Cannot verify the current memory file for deletion recovery")
            values, _ = _read(home, target, MemoryStore._parse_entries(raw))
            if values:
                result[target] = sorted(values)
    return result


def _read(home, target, live_entries):
    try:
        values = json.loads(_ledger_path(home, target).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set(), False
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise OSError("Cannot read the file-memory deletion ledger") from exc
    if (not isinstance(values, dict) or values.keys() - {"retired", "removing", "adding"}
            or not valid_fingerprints(values.get("retired"))
            or not valid_fingerprints(values.get("removing", [])) or not valid_fingerprints(values.get("adding", []))):
        raise OSError("Invalid file-memory deletion ledger")
    records = set(values["retired"])
    live = {_fingerprint(target, entry) for entry in live_entries}
    records.update(set(values.get("removing", [])) - live)
    records.difference_update(set(values.get("adding", [])) & live)
    return records, bool(values.get("removing") or values.get("adding"))


def valid_fingerprints(values):
    return isinstance(values, list) and all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in values)


def _save(home, target, values, removing=(), adding=()):
    path = _ledger_path(home, target)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = {"retired": sorted(values)}
    if removing or adding:
        data.update(removing=sorted(removing), adding=sorted(adding))
    atomic_write_text(path, json.dumps(data), mode=0o600, fsync_dir=True)


@contextmanager
def record_memory_change(home, target, before, after, *, age_changes=()):
    """Called under the memory file lock. Record removals before publishing the new file.

    A pending edit is resolved against the live memory file under this same lock
    if the process stopped between the two atomic file publications.
    """
    from tools.memory_tool_store import ENTRY_DELIMITER, MemoryStore

    target = "user" if target == "user" else "memory"
    written = ENTRY_DELIMITER.join(after).replace("\r\n", "\n").replace("\r", "\n")
    old, new = set(before), set(MemoryStore._parse_entries(written))
    records, pending = _read(home, target, old)
    retiring = {_fingerprint(target, entry) for entry in old - new} - records
    revived = records.intersection(_fingerprint(target, entry) for entry in new - old)
    if retiring or revived or pending:
        _save(home, target, records, retiring, revived)
    from tools.memory_age import record_age_change
    from tools.memory_history import record_change
    with record_age_change(home, target, old, new, age_changes), record_change(home, target, old, new, age_changes):
        yield
    if retiring or revived:
        _save(home, target, (records | retiring) - revived)


def memory_location(path: Path, root: Path):
    """Recognize root and named-profile memories, including the legacy root file names."""
    location = None
    for candidate, base in ((path.absolute(), root.absolute()), (path.resolve(), root.resolve())):
        try:
            parts = candidate.relative_to(base).parts
        except ValueError:
            continue
        home = base
        if len(parts) >= 3 and os.path.normcase(parts[0]) == "profiles":
            home, parts = base.joinpath(*parts[:2]), parts[2:]
        if len(parts) == 2 and os.path.normcase(parts[0]) == "memories":
            parts = parts[1:]
        if len(parts) == 1:
            for filename, target in _FILES.items():
                if os.path.normcase(parts[0]) == os.path.normcase(filename):
                    candidate_location = home.resolve(), filename, target
                    if location is not None and location != candidate_location:
                        raise OSError("Memory archive destination belongs to two different memory targets")
                    location = candidate_location
    return location


@contextmanager
def restore_copy(location, *, portable=(), dated_snapshot=None, canonical=True):
    """Take the same lock as add/edit/forget through the caller's atomic publication."""
    from tools.memory_tool_store import ENTRY_DELIMITER, MemoryStore
    from tools.memory_age import prune_locked, restore_dates, settle_before_restore
    from tools import memory_history

    home, filename, target = location
    live = home / "memories" / filename
    with MemoryStore._file_lock(live):
        settle_before_restore(home, target, live)
        history = canonical and memory_history.has_history(home, target)
        if not history and not dated_snapshot and not portable and not _has_ledger(home, target):
            yield None
            return
        raw, readable = MemoryStore._read_raw_checked(live)
        if not readable:
            raise OSError("Cannot verify current memory entries before restore")
        existing = MemoryStore._parse_entries(raw)
        records, pending = _read(home, target, existing)
        blocked = records.union(portable)
        if pending or blocked != records:
            _save(home, target, blocked)
        if not history and not blocked and not dated_snapshot:
            yield None
            return

        def copy_entries(src, dst):
            data = src.read()
            try:
                text = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
            except UnicodeError as exc:
                raise OSError("Cannot check archived memory against the deletion ledger") from exc
            entries = MemoryStore._parse_entries(text)
            kept = [entry for entry in entries if _fingerprint(target, entry) not in blocked]
            if dated_snapshot is not None:
                if hashlib.sha256(data).hexdigest() != dated_snapshot["sha256"]:
                    raise OSError("First-write metadata does not match the restored memory file")
                archived_keys = {_fingerprint(target, entry) for entry in entries}
                if dated_snapshot["dates"].keys() - archived_keys:
                    raise OSError("First-write date refers to an entry outside the restored file")
                publication.enter_context(restore_dates(home, target, existing, kept, dated_snapshot["dates"]))
            if history:
                publication.enter_context(memory_history.record_change(home, target, existing, kept, ()))
            dst.write(data if len(kept) == len(entries) else ENTRY_DELIMITER.join(kept).encode("utf-8"))

        with ExitStack() as publication:
            yield copy_entries
        if dated_snapshot is not None:
            try:
                prune_locked(live, target)
            except RuntimeError as exc:
                raise OSError("Restored memory was published, but its five-year prune could not finish") from exc
