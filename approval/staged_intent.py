"""Durable, single-use authorization for reviewed memory and skill writes."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
import time
from dataclasses import dataclass

from hermes_cli.home_data_layout import ADELE_RUNTIME_DIR
from hermes_cli.sqlite_util import open_db, transaction
from hermes_constants import get_default_hermes_root, get_hermes_home


class StagedIntentError(ValueError):
    """The proposal needs a new review or its effect has already been attempted."""


@dataclass(frozen=True)
class ReviewedWrite:
    base: str
    fleet_version: str | None
    expires_at: float

    def require_current(self) -> None:
        from agent.estop import FleetExecutionBlocked, require_fleet_execution_version

        if time.time() >= self.expires_at:
            raise StagedIntentError("The approval expired before the write could start.")
        try:
            require_fleet_execution_version(self.fleet_version)
        except FleetExecutionBlocked as exc:
            raise StagedIntentError(str(exc)) from exc


def digest(value) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def _connect():
    directory = get_default_hermes_root().resolve() / ADELE_RUNTIME_DIR
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or (
        os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077)
    ):
        raise StagedIntentError("The approval journal directory is not private.")
    path = directory / "write-approvals.db"
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise StagedIntentError("The approval journal is not a regular file.")
    return open_db(path, db_label="staged write approvals", synchronous_full=True, initialize=_schema)


def _schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS reviews (
            profile TEXT NOT NULL, subsystem TEXT NOT NULL, proposal TEXT NOT NULL,
            reviewer TEXT NOT NULL, token TEXT NOT NULL UNIQUE, digest TEXT NOT NULL,
            base TEXT NOT NULL, fleet_version TEXT, expires_at REAL NOT NULL,
            PRIMARY KEY (profile, subsystem, proposal, reviewer)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS attempts (
            profile TEXT NOT NULL, subsystem TEXT NOT NULL, proposal TEXT NOT NULL,
            reviewer TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (profile, subsystem, proposal)
        )
    """)


def _scope(subsystem: str, proposal: str) -> tuple[str, str, str]:
    return str(get_hermes_home().resolve()), subsystem, proposal


def _attempt(conn, scope):
    return conn.execute(
        "SELECT state FROM attempts WHERE profile=? AND subsystem=? AND proposal=?", scope
    ).fetchone()


def _check_unclaimed(conn, scope) -> None:
    row = _attempt(conn, scope)
    if row is None:
        return
    if row["state"] == "applying":
        raise StagedIntentError("Application is in progress or its result is unknown. Check the target before recreating it.")
    raise StagedIntentError(f"This proposal was already processed ({row['state']}).")


def issue(subsystem: str, record: dict, reviewer: str, base: str, fleet_version: str | None,
          ttl: int, *, read_pending) -> str:
    scope = _scope(subsystem, record["id"])
    fingerprint = digest(record)
    token = secrets.token_hex(16)
    with transaction(_connect(), immediate=True) as conn:
        _check_unclaimed(conn, scope)
        if read_pending(subsystem, record["id"]) != record:
            raise StagedIntentError("The proposal changed while being reviewed. Open it again.")
        now = time.time()
        conn.execute("DELETE FROM reviews WHERE expires_at<=?", (now,))
        conn.execute(
            """INSERT OR REPLACE INTO reviews
               (profile, subsystem, proposal, reviewer, token, digest, base, fleet_version, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (*scope, reviewer, token, fingerprint, base, fleet_version, now + ttl),
        )
    return f"{record['id']}.{token}"


def claim(subsystem: str, reference: str, reviewer: str, *, read_pending) -> tuple[dict, ReviewedWrite]:
    proposal, sep, token = reference.partition(".")
    if not sep or len(token) != 32:
        raise StagedIntentError("Open the proposal with the review command and use its approval reference.")
    scope = _scope(subsystem, proposal)
    with transaction(_connect(), immediate=True) as conn:
        _check_unclaimed(conn, scope)
        review = conn.execute(
            """SELECT * FROM reviews WHERE profile=? AND subsystem=? AND proposal=?
               AND reviewer=? AND token=? AND expires_at>?""",
            (*scope, reviewer, token, time.time()),
        ).fetchone()
        if review is None:
            raise StagedIntentError("The approval reference is invalid or expired. Open a new review.")
        record = read_pending(subsystem, proposal)
        if record is None or digest(record) != review["digest"]:
            raise StagedIntentError("The reviewed proposal changed or was removed. Open a new review.")
        conn.execute(
            """INSERT INTO attempts (profile, subsystem, proposal, reviewer, digest, state, updated_at)
               VALUES (?, ?, ?, ?, ?, 'applying', ?)""",
            (*scope, reviewer, review["digest"], time.time()),
        )
        conn.execute("DELETE FROM reviews WHERE profile=? AND subsystem=? AND proposal=?", scope)
    return record, ReviewedWrite(review["base"], review["fleet_version"], review["expires_at"])


def finish(subsystem: str, proposal: str, *, applied: bool) -> None:
    with transaction(_connect(), immediate=True) as conn:
        conn.execute(
            """UPDATE attempts SET state=?, updated_at=?
               WHERE profile=? AND subsystem=? AND proposal=? AND state='applying'""",
            ("applied" if applied else "refused", time.time(), *_scope(subsystem, proposal)),
        )


def reject(subsystem: str, proposal: str, *, discard_pending) -> bool:
    scope = _scope(subsystem, proposal)
    with transaction(_connect(), immediate=True) as conn:
        row = _attempt(conn, scope)
        if row is not None and row["state"] == "applying":
            _check_unclaimed(conn, scope)
        if not discard_pending(subsystem, proposal):
            return False
        conn.execute("DELETE FROM reviews WHERE profile=? AND subsystem=? AND proposal=?", scope)
    return True
