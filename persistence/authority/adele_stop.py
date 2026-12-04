"""Durable Adele stop state shared by the Hermes profiles under one fleet root.

Mutations belong to the trusted control service. A subject string identifies a
caller that service has already authenticated and authorized.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from hermes_cli.sqlite_util import open_db, transaction

_DIRECTORY = "adele-control"
_DATABASE = "stop.db"


class StopStateUnavailable(RuntimeError):
    """The fleet stop state cannot be verified."""


class StopControlConflict(ValueError):
    """The request would conflict with control state or an earlier request."""


@dataclass(frozen=True)
class StopState:
    authority_epoch: str
    generation: int
    state_revision: int
    latched: bool
    engaged_at: str


def _database(root: Path) -> Path | None:
    directory = root / _DIRECTORY
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise StopStateUnavailable("Adele control directory is invalid")
    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise StopStateUnavailable("Adele control directory must be private to its owner")
    return directory / _DATABASE


def _existing_database(path: Path, *, read_only: bool) -> sqlite3.Connection:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise StopStateUnavailable("Adele stop database is invalid")
    # An existing control directory with a missing database is an outage.
    # SQLite must never silently recreate that database for an ordinary read or write.
    mode = "ro" if read_only else "rw"
    conn = sqlite3.connect(f"{path.absolute().as_uri()}?mode={mode}", uri=True,
                           timeout=0.05 if read_only else 1.0)
    try:
        conn.row_factory = sqlite3.Row
        if not read_only:
            conn.execute("PRAGMA synchronous=FULL")
    except BaseException:
        conn.close()
        raise
    return conn


def _current(conn: sqlite3.Connection) -> StopState:
    row = conn.execute("SELECT * FROM stop_state WHERE singleton=1").fetchone()
    if row is None:
        raise StopStateUnavailable("Adele stop state is missing")
    return StopState(row["authority_epoch"], row["generation"], row["state_revision"],
                     bool(row["latched"]), row["engaged_at"])


def read_stop_state(root: Path) -> StopState | None:
    """Return None before provisioning. A provisioned store must remain readable."""
    try:
        path = _database(root)
        if path is None:
            return None
        with transaction(_existing_database(path, read_only=True)) as conn:
            return _current(conn)
    except (OSError, sqlite3.Error) as exc:
        raise StopStateUnavailable("Unable to verify Adele fleet stop state") from exc


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE stop_state (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            authority_epoch TEXT NOT NULL,
            generation INTEGER NOT NULL CHECK (generation >= 1),
            state_revision INTEGER NOT NULL CHECK (state_revision >= generation),
            latched INTEGER NOT NULL CHECK (latched IN (0, 1)),
            engaged_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE stop_requests (
            subject TEXT NOT NULL,
            request_id TEXT NOT NULL,
            meaning TEXT NOT NULL,
            authority_epoch TEXT NOT NULL,
            generation INTEGER NOT NULL,
            state_revision INTEGER NOT NULL,
            engaged_at TEXT NOT NULL,
            PRIMARY KEY (subject, request_id)
        )
    """)


def _stop_writer(root: Path) -> tuple[sqlite3.Connection, bool]:
    directory = root / _DIRECTORY
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        path = _database(root)
        if path is None:
            raise StopStateUnavailable("Adele control directory disappeared")
        return _existing_database(path, read_only=False), False
    path = directory / _DATABASE
    from utils.files import fsync_directory

    fsync_directory(root)
    # The private directory exists before the DB is committed. Readers hold
    # dispatch if they arrive during initialization or after a provisioning failure.
    return open_db(path, db_label="Adele fleet stop", synchronous_full=True,
                   busy_timeout_ms=1000), True


def record_emergency_stop(
    root: Path, *, subject: str, request_id: str, reason: str = "",
) -> tuple[StopState, bool]:
    """Latch the fleet and atomically record the receipt for this authorized request."""
    for value in (subject, request_id):
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            raise ValueError("Adele stop subject and request ID must be nonempty and bounded")
    if not isinstance(reason, str) or len(reason) > 1024:
        raise ValueError("Adele stop reason must be a string of at most 1024 characters")
    # The receipt needs the meaning for dedupe. Keeping a digest avoids retaining
    # free-form text that could include sensitive incident details.
    meaning = hashlib.sha256(reason.encode("utf-8")).hexdigest()
    try:
        writer, created = _stop_writer(root)
        with transaction(writer, immediate=True) as conn:
            if created:
                _create_schema(conn)
            prior = conn.execute(
                "SELECT * FROM stop_requests WHERE subject=? AND request_id=?",
                (subject, request_id),
            ).fetchone()
            if prior is not None:
                if prior["meaning"] != meaning:
                    raise StopControlConflict("Adele stop request ID was reused with different meaning")
                receipt = StopState(prior["authority_epoch"], prior["generation"],
                                    prior["state_revision"], True, prior["engaged_at"])
                return receipt, True

            previous = None if created else _current(conn)
            state = StopState(
                uuid4().hex if previous is None else previous.authority_epoch,
                1 if previous is None else previous.generation + 1,
                1 if previous is None else previous.state_revision + 1,
                True, datetime.now(UTC).isoformat(),
            )
            conn.execute(
                """INSERT INTO stop_state VALUES (1, ?, ?, ?, 1, ?)
                   ON CONFLICT(singleton) DO UPDATE SET generation=excluded.generation,
                     state_revision=excluded.state_revision, latched=1, engaged_at=excluded.engaged_at""",
                (state.authority_epoch, state.generation, state.state_revision, state.engaged_at),
            )
            conn.execute(
                """INSERT INTO stop_requests VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (subject, request_id, meaning, state.authority_epoch, state.generation,
                 state.state_revision, state.engaged_at),
            )
            return state, False
    except (OSError, sqlite3.Error) as exc:
        raise StopStateUnavailable("Unable to record Adele fleet stop") from exc
