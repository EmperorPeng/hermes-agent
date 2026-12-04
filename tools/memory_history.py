"""Content-free, profile-local history for entries currently present in built-in memory."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
import hashlib
import re

from tools import memory_age
from tools.memory_retention import _fingerprint, _ledger_path, valid_fingerprints


_source = ContextVar("builtin_memory_write_source", default=None)
_ID = re.compile(r"[0-9a-f]{32}")
_CALL = re.compile(r"[0-9a-f]{64}")
# Some runtime session keys are user labels or chat addresses. Only retain
# fixed-shape machine IDs which the operator can use to look up a conversation.
_SESSION = re.compile(r"(?:[0-9]{8}_[0-9]{6}_[0-9a-f]{6,12}|local-[0-9a-f]{64}|room_[0-9a-f]{32})")
_SOURCES = ("operator", "tool", "background_review", "store", "approved_proposal")
_REFERENCES = (("receipt", _ID), ("session", _SESSION), ("call_hash", _CALL))


def call_hash(session, call):
    return hashlib.sha256((session + "\0" + call).encode("utf-8")).hexdigest()


def path_for(home, target):
    return _ledger_path(home, target).with_name(target + "-history.json")


def has_history(home, target):
    try:
        path_for(home, target).stat()
    except FileNotFoundError:
        return False
    return True


def tool_source(home):
    from approval.dispatch_journal import current_tool_receipt
    from tools.skill_provenance import is_background_review

    source = {"source": "background_review" if is_background_review() else "tool"}
    dispatch = current_tool_receipt("memory", home)
    if dispatch:
        receipt, identity = dispatch
        if _ID.fullmatch(receipt):
            source["receipt"] = receipt
        if _SESSION.fullmatch(identity.session):
            source["session"] = identity.session
            source["call_hash"] = call_hash(identity.session, identity.call)
    return source


def proposal_source(record):
    source = {"source": "approved_proposal", "proposal": record["id"]}
    origin = record.get("memory_evidence")
    if isinstance(origin, dict):
        if origin.get("source") in ("tool", "background_review"):
            source["proposed_by"] = origin["source"]
        for field, pattern in _REFERENCES:
            if isinstance(origin.get(field), str) and pattern.fullmatch(origin[field]):
                source[field] = origin[field]
    return source


@contextmanager
def write_source(source):
    token = _source.set(source)
    try:
        yield
    finally:
        _source.reset(token)


def _validate(value):
    if not isinstance(value, dict) or not valid_fingerprints(list(value)):
        raise OSError("Invalid memory history index")
    for events in value.values():
        if not isinstance(events, list) or not events:
            raise OSError("Invalid memory revision history")
        for event in events:
            if (not isinstance(event, dict) or not {"source", "action", "at"} <= event.keys()
                    or event.keys() - {"source", "action", "at", "receipt", "session", "call_hash", "proposal", "proposed_by", "formation"}
                    or event["source"] not in _SOURCES or event["action"] not in ("add", "edit")
                    or event.get("proposed_by") not in (None, "tool", "background_review")
                    or not isinstance(event["at"], str)
                    or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}\+00:00", event["at"])):
                raise OSError("Invalid memory history event")
            if "formation" in event:
                item = event["formation"]
                if (not isinstance(item, dict) or set(item) != {"conversations", "first_day", "last_day"}
                        or type(item["conversations"]) is not int or item["conversations"] < 2
                        or any(not isinstance(item[k], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", item[k])
                               for k in ("first_day", "last_day")) or item["first_day"] > item["last_day"]):
                    raise OSError("Invalid memory formation evidence")
            for field, pattern in (*_REFERENCES, ("proposal", _ID)):
                if field in event and (not isinstance(event[field], str) or not pattern.fullmatch(event[field])):
                    raise OSError("Invalid memory evidence reference")
    return value


def _read(home, target, entries):
    keys = {_fingerprint(target, entry) for entry in entries}
    return memory_age.read_active_metadata(path_for(home, target), keys, _validate)


def settle_live(home, target, entries):
    histories, pending = _read(home, target, entries)
    if pending:
        memory_age._save(path_for(home, target), {"known": histories})
    return histories


@contextmanager
def record_change(home, target, before, after, changes):
    """Carry one exact entry's lineage through edits, and drop it on removal."""
    from tools.memory_tool_store import MemoryStore

    previous = settle_live(home, target, before)
    lineage = {entry: previous.get(_fingerprint(target, entry), []) for entry in before}
    now = datetime.now(UTC).isoformat(timespec="microseconds")
    source = dict(_source.get() or {"source": "store"})
    observations = source.pop("observations", {})
    for old, new in changes:
        if old == new:
            continue
        history = lineage.pop(old, []) if old is not None else []
        if new is None or (old is None and new in lineage):
            continue
        action = "add" if old is None else "edit"
        event = {**source, "action": action, "at": now}
        if evidence := observations.get(_fingerprint(target, new)):
            event["formation"] = evidence
        # Multiple entries collapsed to identical text have no unique earlier lineage.
        lineage[new] = [event] if new in lineage else [*history, event]
    normalized = {}
    for text, events in lineage.items():
        parts = MemoryStore._parse_entries(text.replace("\r\n", "\n").replace("\r", "\n"))
        for part in parts:
            if part in normalized:
                normalized[part] = []  # Ambiguous normalized match.
            else:
                normalized[part] = events
    updated = {_fingerprint(target, entry): normalized[entry] for entry in after if normalized.get(entry)}
    if updated == previous or set(before) == set(after):
        yield
        return
    keys = {_fingerprint(target, entry) for entry in after}
    with memory_age.publish_metadata(path_for(home, target), previous, updated, keys):
        yield


@contextmanager
def locked_entry_events(path, target, selected):
    from tools.memory_tool_store import MemoryStore

    with MemoryStore._file_lock(path):
        raw, ok = MemoryStore._read_raw_checked(path)
        if not ok:
            raise OSError("Cannot read the selected memory file")
        entries = MemoryStore._parse_entries(raw)
        if selected not in entries:
            yield None
        else:
            history, _ = _read(path.parent.parent, target, entries)
            yield history.get(_fingerprint(target, selected), [])


def entry_events(path, target, selected):
    with locked_entry_events(path, target, selected) as events:
        return events
