"""Remove recognized, expired records from Hermes' append-only JSONL audit logs."""

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading

from utils.files import fsync_directory, unlink_files_older_than


_holder = threading.local()
AUDIT_RETENTION_DAYS = 180


def audit_file_lock(path):
    from hermes_cli.auth import _file_lock
    return _file_lock(path.with_suffix(".lock"), _holder, 30, "Audit ledger is busy")


def _iso_timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _expired(line, cutoff, recognize, parse_timestamp):
    try:
        record = json.loads(line)
        if not isinstance(record, dict) or not recognize(record):
            return False
        stamp = parse_timestamp(record["ts"])
        return stamp.utcoffset() is not None and stamp < cutoff
    except (KeyError, ValueError, TypeError, AttributeError, OSError, OverflowError, RecursionError):
        return False


def sweep_audit_files(base, recognize, *, backups=0, temp_prefix, parse_timestamp=_iso_timestamp):
    if base.parent.resolve() != base.parent or base.with_suffix(".lock").is_symlink():
        return
    unlink_files_older_than(base.parent, temp_prefix + "*.tmp", 24 * 3600)
    cutoff = datetime.now(UTC) - timedelta(days=AUDIT_RETENTION_DAYS)
    for index in range(backups + 1):
        path = base.with_name(f"{base.name}.{index}") if index else base
        if path.is_file() and not path.is_symlink():
            try:
                _sweep_one(path, base, cutoff, recognize, temp_prefix, parse_timestamp)
            except FileNotFoundError:
                continue  # rotation or removal since discovery; retry at the next sweep


def _sweep_one(path, base, cutoff, recognize, temp_prefix, parse_timestamp):
    temp = None
    staged = None
    try:
        # The lock pins a complete append boundary. Process the old prefix without holding
        # it, so a large historical ledger doesn't stall cron reporting across workers.
        with path.open("rb") as source:
            with audit_file_lock(base):
                snapshot = os.fstat(source.fileno())
            while (position := source.tell()) < snapshot.st_size:
                line = source.readline(snapshot.st_size - position)
                if not line:
                    return
                if _expired(line, cutoff, recognize, parse_timestamp):
                    if staged is None:
                        staged = tempfile.NamedTemporaryFile(dir=path.parent, prefix=temp_prefix, suffix=".tmp", delete=False)
                        temp = Path(staged.name)
                        # Start the filtered copy only if there is something to remove.
                        source.seek(0)
                elif staged is not None:
                    staged.write(line)
        if staged is None:
            return
        with audit_file_lock(base):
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
