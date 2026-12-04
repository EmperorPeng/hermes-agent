"""Host-local first-write dates for exact entries in the built-in memory files."""

from calendar import monthrange
from contextlib import contextmanager
from datetime import UTC, date, datetime
import hashlib
import json

from tools.memory_retention import _fingerprint, _ledger_path, valid_fingerprints
from utils import atomic_write_text


def age_path(home, target):
    return _ledger_path(home, target).with_name(target + "-ages.json")


def _snapshot(keys):
    return hashlib.sha256("".join(sorted(keys)).encode("ascii")).hexdigest()


def validate_dates(value):
    try:
        if not isinstance(value, dict) or not valid_fingerprints(list(value)):
            raise ValueError
        for day in value.values():
            if date.fromisoformat(day).isoformat() != day:
                raise ValueError
    except (TypeError, ValueError) as exc:
        raise OSError("Invalid first-write dates for built-in memory") from exc
    return value


def _read(home, target, entries):
    keys = {_fingerprint(target, e) for e in entries}
    return read_active_metadata(age_path(home, target), keys, validate_dates)


def read_active_metadata(path, keys, validate):
    """Resolve an interrupted sidecar publication against the live file under its writer lock."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, False
    except (ValueError, RecursionError) as exc:
        raise OSError("Cannot read built-in memory metadata") from exc
    if not isinstance(data, dict) or set(data) not in ({"known"}, {"known", "after", "next"}):
        raise OSError("Invalid built-in memory metadata")
    values = validate(data["known"])
    if "after" in data:
        proposed = validate(data.get("next"))
        if not valid_fingerprints([data["after"]]):
            raise OSError("Invalid built-in memory update fingerprint")
        if _snapshot(keys) == data["after"]:
            values = proposed
    active = {key: value for key, value in values.items() if key in keys}
    return active, "after" in data or len(active) != len(values)


def known_dates(home, target, entries):
    return _read(home, target, entries)[0]


def due(day, today):
    born = date.fromisoformat(day)
    if today.year - born.year != 5:
        return today.year - born.year > 5
    # The fifth anniversary of 29 February is 28 February in a common year.
    anniversary = date(today.year, born.month, min(born.day, monthrange(today.year, born.month)[1]))
    return today >= anniversary


def _save(path, data):
    path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    atomic_write_text(path, json.dumps(data, sort_keys=True), mode=0o600, fsync_dir=True)


def settle_before_restore(home, target, live):
    """Resolve an interrupted write against local contents before a ZIP can replace them."""
    from tools.memory_tool_store import MemoryStore

    path = age_path(home, target)
    try:
        path.stat()
    except FileNotFoundError:
        return
    raw, readable = MemoryStore._read_raw_checked(live)
    if not readable:
        raise OSError("Cannot resolve local first-write dates before memory restore")
    dates, needs_cleanup = _read(home, target, MemoryStore._parse_entries(raw))
    if needs_cleanup:
        _save(path, {"known": dates})


@contextmanager
def record_age_change(home, target, before, after, changes):
    """Prepare dates before disk publication; resolve a crash against the live entry set."""
    from tools.memory_tool_store import MemoryStore

    path = age_path(home, target)
    original, needs_cleanup = _read(home, target, before)
    today = datetime.now(UTC).date().isoformat()
    lineage = {entry: original.get(_fingerprint(target, entry)) for entry in before}
    for old, new in changes:
        if old == new:
            continue
        day = today if old is None else lineage.pop(old, None)
        if new is not None:
            if new not in lineage:
                lineage[new] = day
            elif old is not None:
                # Merged duplicates are indistinguishable. Keep the younger age,
                # or unknown if either origin is unknown, to avoid early removal.
                existing = lineage[new]
                lineage[new] = max(existing, day) if existing and day else None
    # Disk parsing strips padding, normalizes line endings and splits each
    # embedded delimiter, including those supplied as part of a single add.
    parsed = {}
    for value, day in lineage.items():
        for entry in MemoryStore._parse_entries(value.replace("\r\n", "\n").replace("\r", "\n")):
            if entry in parsed:
                earlier = parsed[entry]
                parsed[entry] = max(earlier, day) if earlier and day else None
            else:
                parsed[entry] = day
    keys = {_fingerprint(target, entry) for entry in after}
    updated = {_fingerprint(target, entry): parsed[entry] for entry in after if parsed.get(entry)}
    if original == updated or set(before) == set(after):
        if needs_cleanup:
            _save(path, {"known": original})
        yield
        return
    with publish_metadata(path, original, updated, keys):
        yield


@contextmanager
def publish_metadata(path, original, updated, keys):
    _save(path, {"known": original, "after": _snapshot(keys), "next": updated})
    yield
    _save(path, {"known": updated})


@contextmanager
def restore_dates(home, target, existing, kept, imported_dates):
    """Only newly introduced entries can acquire a date from the incoming snapshot."""
    local = known_dates(home, target, existing)
    existing_keys = {_fingerprint(target, entry) for entry in existing}
    kept_keys = {_fingerprint(target, entry) for entry in kept}
    updated = {key: day for key, day in local.items() if key in kept_keys}
    for key in kept_keys - existing_keys:
        if key in imported_dates:
            updated[key] = imported_dates[key]
    if updated == local:
        yield
        return
    with publish_metadata(age_path(home, target), local, updated, kept_keys):
        yield


def prune_file(path, target):
    """Prune under the writer lock and register the removals with restore protection."""
    from tools.memory_tool_store import MemoryStore
    from tools.memory_history import has_history

    try:
        path.stat()
    except FileNotFoundError:
        # An interrupted reset may have removed the file before its metadata
        # was finalized. Reconcile under the writer lock when evidence exists.
        if not has_history(path.parent.parent, target):
            return [], 0
    with MemoryStore._file_lock(path):
        return prune_locked(path, target)


def prune_locked(path, target):
    from tools.memory_retention import record_memory_change
    from tools.memory_tool_store import MemoryStore
    from tools.memory_history import settle_live

    home = path.parent.parent
    raw, readable = MemoryStore._read_raw_checked(path)
    if not readable:
        raise OSError("Cannot read built-in memory during its retention check")
    entries = MemoryStore._parse_entries(raw)
    settle_live(home, target, entries)
    dates = known_dates(home, target, entries)
    today = datetime.now(UTC).date()
    expired = {key for key, day in dates.items() if due(day, today)}
    kept = [e for e in entries if _fingerprint(target, e) not in expired]
    if expired:
        with record_memory_change(home, target, entries, kept):
            MemoryStore._write_file(path, kept)
    return kept, len(entries) - len(kept)
