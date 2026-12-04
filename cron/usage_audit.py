"""Retention of the per-profile cron fire usage ledger."""

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading

from utils.files import fsync_directory, unlink_files_older_than


_holder = threading.local()


def _lock(path):
    from hermes_cli.auth import _file_lock
    return _file_lock(path.with_suffix(".lock"), _holder, 30, "Cron usage audit ledger is busy")


def append_record(path, line):
    with _lock(path), path.open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")


def _expired(line, cutoff):
    try:
        record = json.loads(line)
        if (not isinstance(record, dict) or not isinstance(record.get("job_id"), str) or not record["job_id"]
                or not isinstance(record.get("fire_id"), str) or not re.fullmatch("[a-f0-9]{32}", record["fire_id"])):
            return False
        stamp = datetime.fromisoformat(record["ts"].replace("Z", "+00:00"))
        return stamp.utcoffset() is not None and stamp < cutoff
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        return False


def prune_usage_audit():
    """Prune recognized fire records by event time; keep concurrent appends and unknown rows."""
    from hermes_constants import get_hermes_home
    path = get_hermes_home().resolve() / "cron" / "usage_audit.jsonl"
    if path.parent.resolve() != path.parent:
        return
    unlink_files_older_than(path.parent, ".usage-audit-*.tmp", 24 * 3600)
    if not path.is_file() or path.is_symlink() or path.with_suffix(".lock").is_symlink():
        return
    cutoff = datetime.now(UTC) - timedelta(days=180)
    temp = None
    staged = None
    try:
        # The lock pins a complete append boundary. Process the old prefix without holding
        # it, so a large historical ledger doesn't stall cron reporting across workers.
        with path.open("rb") as source:
            with _lock(path):
                snapshot = os.fstat(source.fileno())
            while (position := source.tell()) < snapshot.st_size:
                line = source.readline(snapshot.st_size - position)
                if not line:
                    return
                if _expired(line, cutoff):
                    if staged is None:
                        staged = tempfile.NamedTemporaryFile(dir=path.parent, prefix=".usage-audit-", suffix=".tmp", delete=False)
                        temp = Path(staged.name)
                        # Start the filtered copy only if there is something to remove.
                        source.seek(0)
                elif staged is not None:
                    staged.write(line)
        if staged is None:
            return
        with _lock(path):
            with path.open("rb") as current:
                info = os.fstat(current.fileno())
                if not os.path.samestat(info, snapshot) or info.st_size < snapshot.st_size:
                    return
                current.seek(snapshot.st_size)
                shutil.copyfileobj(current, staged)
            staged.flush()
            os.fsync(staged.fileno())
            staged.close()
            os.replace(temp, path)
            fsync_directory(path.parent)
    finally:
        if staged is not None:
            staged.close()
        if temp is not None:
            temp.unlink(missing_ok=True)
