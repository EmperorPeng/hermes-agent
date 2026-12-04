"""The fleet's single local Codex usage reservation and uncertain-outcome hold."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from hermes_cli.home_data_layout import ADELE_RUNTIME_DIR
from persistence.authority.adele_worker_lifetime import _open_lock

_RECORD_LIMIT = 16 * 1024
_PROVIDER_ID = re.compile(r"[A-Za-z0-9_.:-]{1,200}", re.ASCII)


class CodexUsageUnavailable(RuntimeError):
    """The fleet cannot safely admit a new Codex operation."""


class CodexUsageBusy(CodexUsageUnavailable):
    """Another local operation owns the reservation."""


class CodexUsageConflict(ValueError):
    """The operator's reconciliation does not match the current hold."""


class CodexUsageSlot:
    def __init__(self, root: Path, fd: int):
        self._root = root
        self._fd = fd

    def _read(self) -> tuple[dict, int]:
        try:
            os.lseek(self._fd, 0, os.SEEK_SET)
            with os.fdopen(os.dup(self._fd), "rb") as stream:
                raw = stream.read(_RECORD_LIMIT + 1)
            if not raw:
                return {"state": "idle"}, 0
            if len(raw) > _RECORD_LIMIT:
                raise ValueError("invalid Codex usage record size")
            pending, separator, resolution = raw.partition(b"\n")
            record = json.loads(pending)
            if (not separator or not isinstance(record, dict) or record.get("state") != "pending"
                    or not isinstance(record.get("hold_id"), str) or not record["hold_id"]):
                raise ValueError("invalid Codex usage record")
            # Records are appended after the durable pending line. Ignore a torn final
            # append so a crash cannot turn an identified or unidentified hold into idle.
            pending_end = len(pending) + 1
            for line in resolution.split(b"\n")[:-1]:
                entry = json.loads(line)
                if (not isinstance(entry, dict) or entry.get("hold_id") != record["hold_id"]
                        or record["state"] != "pending"):
                    raise ValueError("Invalid Codex usage record continuation")
                if entry.get("state") == "turn_identified":
                    turn_id = entry.get("turn_id")
                    if "turn_id" in record or not isinstance(turn_id, str) or not _PROVIDER_ID.fullmatch(turn_id):
                        raise ValueError("Invalid Codex turn association")
                    record["turn_id"] = turn_id
                    pending_end += len(line) + 1
                elif entry.get("state") == "resolved":
                    record.update(entry)
                else:
                    raise ValueError("Invalid Codex usage record state")
            return record, pending_end
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise CodexUsageUnavailable("Adèle could not verify the Codex usage reservation") from exc

    def read(self) -> dict:
        return self._read()[0]

    def _write(self, record: dict | None, *, offset: int = 0) -> None:
        body = (b"" if record is None else
                json.dumps(record, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n")
        if offset + len(body) > _RECORD_LIMIT:
            raise CodexUsageUnavailable("Adèle could not record the Codex usage reservation")
        try:
            os.ftruncate(self._fd, offset)
            os.lseek(self._fd, offset, os.SEEK_SET)
            with os.fdopen(os.dup(self._fd), "wb") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as exc:
            raise CodexUsageUnavailable("Adèle could not save the Codex usage reservation") from exc

    def require_available(self) -> None:
        if self.read()["state"] == "pending":
            raise CodexUsageUnavailable("Adèle is holding Codex usage until an earlier operation is reconciled")

    def begin(self, operation: str, thread_id: str) -> None:
        """Persist uncertainty before the RPC can leave this process."""
        self.require_available()
        # Persist the lock file and its parent path before dispatch, including the first use.
        for directory in (self._root / ADELE_RUNTIME_DIR, self._root):
            try:
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError as exc:
                raise CodexUsageUnavailable("Adèle could not make the Codex reservation durable") from exc
        self._write({
            "state": "pending", "hold_id": uuid4().hex, "operation": operation,
            "thread_id": thread_id, "recorded_at": datetime.now(UTC).isoformat(),
        })

    def identify_turn(self, thread_id: str, turn_id: str) -> None:
        """Append an accepted provider turn ID without rewriting the pre-dispatch hold."""
        if not isinstance(turn_id, str) or not _PROVIDER_ID.fullmatch(turn_id):
            return
        record, offset = self._read()
        if record["state"] != "pending" or not thread_id or record.get("thread_id") != thread_id:
            raise CodexUsageUnavailable("Adèle could not associate the accepted turn with its Codex reservation")
        if "turn_id" in record:
            if record["turn_id"] != turn_id:
                raise CodexUsageUnavailable("Adèle observed conflicting Codex turn IDs for one reservation")
            return
        self._write({"state": "turn_identified", "hold_id": record["hold_id"], "turn_id": turn_id}, offset=offset)

    def finish(self) -> None:
        """Release after a proven terminal response or a known pre-dispatch refusal."""
        self._write(None)

    def reconcile(self, hold_id: str, *, subject: str, request_id: str, evidence_ref: str) -> bool:
        record, pending_end = self._read()
        if (record["state"] == "resolved" and record.get("hold_id") == hold_id
                and record.get("subject") == subject and record.get("request_id") == request_id
                and record.get("evidence_ref") == evidence_ref):
            return True
        if record["state"] != "pending" or record.get("hold_id") != hold_id:
            raise CodexUsageConflict("Adele reconciliation refers to a different Codex usage hold")
        self._write({"hold_id": hold_id, "state": "resolved", "subject": subject, "request_id": request_id,
                     "evidence_ref": evidence_ref, "resolved_at": datetime.now(UTC).isoformat()}, offset=pending_end)
        return False


@contextmanager
def codex_usage_slot(root: Path, *, create: bool = True):
    """Hold an exclusive slot across usage checking, dispatch, and completion."""
    if os.name != "posix":
        raise CodexUsageUnavailable("Adèle requires its WSL/POSIX usage authority for Codex")
    import fcntl

    try:
        fd = _open_lock(root, "codex", create=create)
    except FileNotFoundError:
        if not create:
            raise
        raise CodexUsageUnavailable("Adèle could not open the Codex usage reservation") from None
    except OSError as exc:
        raise CodexUsageUnavailable("Adèle could not open the Codex usage reservation") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CodexUsageBusy("Another Codex operation already holds Adèle's usage reservation") from exc
        except OSError as exc:
            raise CodexUsageUnavailable("Adèle could not lock the Codex usage reservation") from exc
        yield CodexUsageSlot(root, fd)
    finally:
        os.close(fd)


def read_codex_usage_hold(root: Path) -> dict:
    try:
        with codex_usage_slot(root, create=False) as slot:
            record = slot.read()
            fields = {"state", "hold_id", "operation", "recorded_at"}
            status = {name: record[name] for name in fields if name in record}
            if record["state"] == "pending":
                for name in ("thread_id", "turn_id"):
                    value = record.get(name)
                    if isinstance(value, str) and _PROVIDER_ID.fullmatch(value):
                        status[name] = value
            return status
    except FileNotFoundError:
        return {"state": "idle"}
    except CodexUsageBusy:
        return {"state": "active"}
    except CodexUsageUnavailable:
        return {"state": "unavailable"}
