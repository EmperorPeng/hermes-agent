"""Durable Adele stop state shared by the Hermes profiles under one fleet root.

Mutations belong to the trusted control service. A subject string identifies a
caller that service has already authenticated and authorized.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from hermes_cli.home_data_layout import ADELE_CONTROL_DIR
from hermes_cli.sqlite_util import add_column_if_missing, open_db, transaction
from persistence.authority.adele_worker_lifetime import detached_workers_present

_DATABASE = "stop.db"
_OBSERVATION_TTL_SECONDS = 15
_OBSERVATION_LIMIT = 128
GATEWAY_WORK_CATEGORIES = (
    "session_turns", "in_process_workers", "managed_workers",
    "side_agents", "deferred_workers", "legacy_turns",
    "api_work", "api_workers", "async_delegations", "async_delegation_workers", "cron_runs",
    "cron_worker_teardowns", "detached_cron_workers", "kanban_clients", "codex_model_operations",
)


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

    @property
    def execution_version(self) -> str:
        return f"{self.authority_epoch}:{self.generation}"


def _database(root: Path) -> Path | None:
    directory = root / ADELE_CONTROL_DIR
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
    return _state_from_row(row)


def _state_from_row(row: sqlite3.Row) -> StopState:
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


def read_detached_worker_presence(root: Path) -> dict[str, bool]:
    try:
        return detached_workers_present(root)
    except OSError as exc:
        raise StopStateUnavailable("Unable to verify detached worker process lifetime") from exc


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


def _ensure_authority_schema(conn: sqlite3.Connection) -> None:
    add_column_if_missing(conn, "stop_state", "runtime_instance", "runtime_instance TEXT")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stop_state_restores (
            restore_id TEXT PRIMARY KEY,
            opened_at TEXT NOT NULL
        )
    """)


def _rotate_authority(
    conn: sqlite3.Connection, state: StopState, *, runtime_instance: str | None, restoring: bool,
) -> StopState:
    next_state = StopState(
        uuid4().hex, state.generation, state.state_revision + 1,
        state.latched or restoring, datetime.now(UTC).isoformat() if restoring else state.engaged_at,
    )
    conn.execute(
        """UPDATE stop_state SET authority_epoch=?, state_revision=?, latched=?, engaged_at=?,
           runtime_instance=? WHERE singleton=1""",
        (next_state.authority_epoch, next_state.state_revision, int(next_state.latched),
         next_state.engaged_at, runtime_instance),
    )
    return next_state


def begin_stop_authority(root: Path, *, runtime_instance: str) -> StopState | None:
    """Start a new incarnation for the Gateway that holds the fleet root reservation."""
    _validate_identifier(runtime_instance)
    try:
        path = _database(root)
        if path is None:
            return None
        with transaction(_existing_database(path, read_only=False), immediate=True) as conn:
            _ensure_authority_schema(conn)
            state = _current(conn)
            row = conn.execute("SELECT runtime_instance FROM stop_state WHERE singleton=1").fetchone()
            if row["runtime_instance"] == runtime_instance:
                return state
            return _rotate_authority(conn, state, runtime_instance=runtime_instance, restoring=False)
    except (OSError, sqlite3.Error) as exc:
        raise StopStateUnavailable("Unable to start Adele fleet stop authority") from exc


def begin_state_restore(root: Path) -> str | None:
    """Latch the fleet before restored session state can replace live state."""
    try:
        path = _database(root)
        if path is None:
            return None
        with transaction(_existing_database(path, read_only=False), immediate=True) as conn:
            _ensure_authority_schema(conn)
            _rotate_authority(conn, _current(conn), runtime_instance=None, restoring=True)
            attempt = uuid4().hex
            conn.execute("INSERT INTO stop_state_restores VALUES (?, ?)",
                         (attempt, datetime.now(UTC).isoformat()))
            return attempt
    except (OSError, sqlite3.Error) as exc:
        raise StopStateUnavailable("Unable to hold Adele fleet before state restore") from exc


def finish_state_restore(root: Path, restore_id: str) -> None:
    """Close the publishing window. A new review is still required to release the latch."""
    try:
        with transaction(_open_existing_writer(root), immediate=True) as conn:
            conn.execute("DELETE FROM stop_state_restores WHERE restore_id=?", (restore_id,))
    except (OSError, sqlite3.Error, StopControlConflict) as exc:
        raise StopStateUnavailable("Unable to close Adele state restore record") from exc


def _ensure_recovery_schema(conn: sqlite3.Connection) -> None:
    _ensure_authority_schema(conn)
    # First-generation stop-only stores already have their receipt rows.
    add_column_if_missing(conn, "stop_requests", "command", "command TEXT NOT NULL DEFAULT 'stop'")
    add_column_if_missing(conn, "stop_requests", "latched", "latched INTEGER NOT NULL DEFAULT 1")
    add_column_if_missing(conn, "stop_requests", "review_id", "review_id TEXT")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stop_recovery_reviews (
            review_id TEXT PRIMARY KEY,
            authority_epoch TEXT NOT NULL,
            generation INTEGER NOT NULL,
            state_revision INTEGER NOT NULL,
            reviewer TEXT NOT NULL,
            evidence_ref TEXT NOT NULL,
            reviewed_at TEXT NOT NULL
        )
    """)
    add_column_if_missing(conn, "stop_recovery_reviews", "observations_digest", "observations_digest TEXT")


def _ensure_observation_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stop_gateway_observations (
            authority_epoch TEXT NOT NULL,
            generation INTEGER NOT NULL,
            executor_id TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            details TEXT NOT NULL,
            PRIMARY KEY (authority_epoch, generation, executor_id)
        )
    """)


def record_gateway_observation(
    root: Path, *, state: StopState, executor_id: str, executor_home: str, remaining: dict[str, int],
    signal_attempted: bool, signal_errors: bool,
) -> bool:
    """Persist a Gateway's own observation only for the matching active stop."""
    _validate_identifier(executor_id)
    try:
        with transaction(_open_existing_writer(root), immediate=True) as conn:
            if not state.latched or _current(conn) != state:
                return False
            _ensure_observation_schema(conn)
            details = json.dumps({"executor_home": executor_home, "remaining": remaining,
                                  "signal_attempted": signal_attempted,
                                  "signal_errors": signal_errors}, sort_keys=True)
            conn.execute(
                """INSERT INTO stop_gateway_observations VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(authority_epoch, generation, executor_id)
                   DO UPDATE SET observed_at=excluded.observed_at, details=excluded.details""",
                (state.authority_epoch, state.generation, executor_id, datetime.now(UTC).isoformat(), details),
            )
            return True
    except (OSError, sqlite3.Error) as exc:
        raise StopStateUnavailable("Unable to record Adele Gateway observation") from exc


def _gateway_observations(conn: sqlite3.Connection, state: StopState) -> list[dict]:
    table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stop_gateway_observations'"
    ).fetchone()
    if table is None:
        return []
    rows = conn.execute(
        """SELECT executor_id, observed_at, details FROM stop_gateway_observations
           WHERE authority_epoch=? AND generation=? ORDER BY executor_id LIMIT ?""",
        (state.authority_epoch, state.generation, _OBSERVATION_LIMIT + 1),
    ).fetchall()
    if len(rows) > _OBSERVATION_LIMIT:
        raise StopStateUnavailable("Adele Gateway observation set exceeds the supported limit")
    return [{**json.loads(row["details"]), "executor_id": row["executor_id"],
             "observed_at": row["observed_at"]} for row in rows]


def gateway_observation_digest(observations: list[dict]) -> str:
    """Bind the reviewed content independently of periodic freshness updates."""
    stable = [{field: value for field, value in row.items() if field != "observed_at"}
              for row in observations]
    return hashlib.sha256(json.dumps(stable, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read_stop_snapshot(root: Path) -> tuple[StopState | None, list[dict] | None]:
    """Read the latch and its reports at one SQLite revision."""
    try:
        path = _database(root)
        if path is None:
            return None, []
        with transaction(_existing_database(path, read_only=True)) as conn:
            conn.execute("BEGIN")
            state = _current(conn)
            if not state.latched:
                return state, []
            try:
                return state, _gateway_observations(conn, state)
            except (sqlite3.Error, TypeError, ValueError, StopStateUnavailable):
                return state, None
    except (OSError, sqlite3.Error) as exc:
        raise StopStateUnavailable("Unable to verify Adele fleet stop state") from exc


def read_gateway_observations(root: Path, state: StopState) -> list[dict]:
    """Read the reports for a specified generation, including historical ones."""
    try:
        path = _database(root)
        if path is None:
            return []
        with transaction(_existing_database(path, read_only=True)) as conn:
            return _gateway_observations(conn, state)
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        raise StopStateUnavailable("Unable to verify Adele Gateway observations") from exc


def _request_receipt(
    conn: sqlite3.Connection, *, subject: str, request_id: str, command: str, meaning: str,
) -> sqlite3.Row | None:
    row = conn.execute("SELECT * FROM stop_requests WHERE subject=? AND request_id=?",
                       (subject, request_id)).fetchone()
    if row is None:
        return None
    if row["command"] != command or row["meaning"] != meaning:
        raise StopControlConflict("Adele control request ID was reused with different meaning")
    return row


def _save_receipt(
    conn: sqlite3.Connection, subject: str, request_id: str, command: str, meaning: str,
    state: StopState, *, review_id: str | None = None,
) -> None:
    conn.execute(
        """INSERT INTO stop_requests (subject, request_id, command, meaning, authority_epoch,
                                      generation, state_revision, engaged_at, latched, review_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (subject, request_id, command, meaning, state.authority_epoch, state.generation,
         state.state_revision, state.engaged_at, int(state.latched), review_id),
    )


def read_emergency_stop_receipt(root: Path, subject: str, request_id: str, meaning: str) -> StopState | None:
    """Read the original latch transaction, including from a first-generation stop-only store."""
    try:
        path = _database(root)
        if path is None:
            return None
        with transaction(_existing_database(path, read_only=True)) as conn:
            row = conn.execute("SELECT * FROM stop_requests WHERE subject=? AND request_id=?",
                               (subject, request_id)).fetchone()
            if row is None:
                return None
            if row["meaning"] != meaning or ("command" in row.keys() and row["command"] != "stop"):
                raise StopControlConflict("Recorded request does not match this emergency stop")
            if "latched" in row.keys() and row["latched"] != 1:
                raise StopStateUnavailable("Recorded emergency stop has an invalid latch state")
            return StopState(row["authority_epoch"], row["generation"], row["state_revision"], True, row["engaged_at"])
    except (OSError, sqlite3.Error) as exc:
        raise StopStateUnavailable("Unable to read Adele emergency stop receipt") from exc


def _validate_identifier(value: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError("Adele control identifiers must be nonempty and bounded")


def _stop_writer(root: Path) -> tuple[sqlite3.Connection, bool]:
    directory = root / ADELE_CONTROL_DIR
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
        _validate_identifier(value)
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
            _ensure_recovery_schema(conn)
            prior = _request_receipt(conn, subject=subject, request_id=request_id,
                                     command="stop", meaning=meaning)
            if prior is not None:
                return _state_from_row(prior), True

            previous = None if created else _current(conn)
            state = StopState(
                uuid4().hex if previous is None else previous.authority_epoch,
                1 if previous is None else previous.generation + 1,
                1 if previous is None else previous.state_revision + 1,
                True, datetime.now(UTC).isoformat(),
            )
            conn.execute(
                """INSERT INTO stop_state (singleton, authority_epoch, generation, state_revision, latched, engaged_at)
                   VALUES (1, ?, ?, ?, 1, ?)
                   ON CONFLICT(singleton) DO UPDATE SET generation=excluded.generation,
                     state_revision=excluded.state_revision, latched=1, engaged_at=excluded.engaged_at""",
                (state.authority_epoch, state.generation, state.state_revision, state.engaged_at),
            )
            _save_receipt(conn, subject, request_id, "stop", meaning, state)
            return state, False
    except (OSError, sqlite3.Error) as exc:
        raise StopStateUnavailable("Unable to record Adele fleet stop") from exc


def _open_existing_writer(root: Path) -> sqlite3.Connection:
    path = _database(root)
    if path is None:
        raise StopControlConflict("Adele fleet stop has not been provisioned")
    return _existing_database(path, read_only=False)


def _require_current_stop(
    conn: sqlite3.Connection, state: StopState, authority_epoch: str, generation: int,
) -> None:
    if state.authority_epoch != authority_epoch:
        raise StopControlConflict("Adele recovery refers to a stale authority")
    if state.generation != generation:
        raise StopControlConflict("Adele recovery refers to a stale stop generation")
    if not state.latched:
        raise StopControlConflict("Adele fleet stop is not active")
    if conn.execute("SELECT 1 FROM stop_state_restores LIMIT 1").fetchone():
        raise StopControlConflict("Adele recovery requires all state restore attempts to settle")


@dataclass(frozen=True)
class GatewayWorkObservation:
    state: str
    valid_until: str | None = None


def gateway_work_observation(state: StopState | None, rows: list[dict] | None,
                             required_homes: frozenset[str]) -> GatewayWorkObservation:
    """Classify only the configured Gateways' reported work for this stop generation."""
    if state is None or not state.latched:
        return GatewayWorkObservation("not_applicable")
    unknown = GatewayWorkObservation("unconfirmed")
    if not rows or not required_homes:
        return unknown
    try:
        homes = [row.get("executor_home") for row in rows]
        if len(homes) != len(required_homes) or set(homes) != required_homes:
            return unknown
        now = datetime.now(UTC)
        deadlines = []
        active = False
        for row in rows:
            observed = datetime.fromisoformat(row["observed_at"])
            age = (now - observed).total_seconds()
            counts = row.get("remaining")
            if (not 0 <= age <= _OBSERVATION_TTL_SECONDS
                    or not isinstance(counts, dict) or counts.keys() != set(GATEWAY_WORK_CATEGORIES)
                    or any(type(value) is not int or value < 0 for value in counts.values())
                    or row.get("signal_errors") is not False):
                return unknown
            active |= any(counts.values())
            deadlines.append(observed + timedelta(seconds=_OBSERVATION_TTL_SECONDS))
    except (KeyError, TypeError, ValueError, OverflowError):
        return unknown
    return GatewayWorkObservation("work_remaining" if active else "no_work_observed", min(deadlines).isoformat())


def _require_reviewable_gateways(
    conn: sqlite3.Connection, state: StopState, required_homes: frozenset[str], expected_digest: str,
) -> None:
    try:
        rows = _gateway_observations(conn, state)
    except (TypeError, ValueError) as exc:
        raise StopStateUnavailable("Adele Gateway observation data is invalid") from exc
    if gateway_work_observation(state, rows, required_homes).state != "no_work_observed":
        raise StopControlConflict("Adele recovery still has active or unconfirmed Gateway work")
    if gateway_observation_digest(rows) != expected_digest:
        raise StopControlConflict("Adele Gateway observations changed since the review")


def _require_detached_worker_quiescence(root: Path) -> None:
    if any(read_detached_worker_presence(root).values()):
        raise StopControlConflict("Adele recovery still has detached worker processes")


def record_recovery_review(
    root: Path, *, subject: str, request_id: str, authority_epoch: str, generation: int,
    evidence_ref: str, observations_digest: str, required_homes: frozenset[str],
) -> tuple[StopState, bool, str]:
    """Record the trusted review and its exact Gateway evidence together.

    Only the trusted recovery service may call this after checking the cause,
    executor dispositions, external effects, and scope. A transport request's
    unverified evidence reference is insufficient.
    """
    for value in (subject, request_id, authority_epoch, evidence_ref, observations_digest):
        _validate_identifier(value)
    if type(generation) is not int or generation < 1:
        raise ValueError("Invalid Adele stop generation")
    meaning = hashlib.sha256(json.dumps(
        [authority_epoch, generation, evidence_ref, observations_digest],
    ).encode("utf-8")).hexdigest()
    try:
        with transaction(_open_existing_writer(root), immediate=True) as conn:
            _ensure_recovery_schema(conn)
            prior = _request_receipt(conn, subject=subject, request_id=request_id,
                                     command="review", meaning=meaning)
            if prior is not None:
                return _state_from_row(prior), True, prior["review_id"]
            state = _current(conn)
            _require_current_stop(conn, state, authority_epoch, generation)
            _require_reviewable_gateways(conn, state, required_homes, observations_digest)
            _require_detached_worker_quiescence(root)
            review_id = uuid4().hex
            conn.execute(
                """INSERT INTO stop_recovery_reviews
                   (review_id, authority_epoch, generation, state_revision, reviewer, evidence_ref,
                    reviewed_at, observations_digest)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (review_id, authority_epoch, generation, state.state_revision, subject,
                 evidence_ref, datetime.now(UTC).isoformat(), observations_digest),
            )
            _save_receipt(conn, subject, request_id, "review", meaning, state, review_id=review_id)
            return state, False, review_id
    except (OSError, sqlite3.Error) as exc:
        raise StopStateUnavailable("Unable to record Adele recovery review") from exc


def record_rearm(
    root: Path, *, subject: str, request_id: str, authority_epoch: str, generation: int, review_id: str,
    required_homes: frozenset[str], trusted_reviewers: frozenset[str],
) -> tuple[StopState, bool]:
    """Release the latch in a new generation after a verified review."""
    for value in (subject, request_id, authority_epoch, review_id):
        _validate_identifier(value)
    if type(generation) is not int or generation < 1:
        raise ValueError("Invalid Adele stop generation")
    meaning = hashlib.sha256(json.dumps([authority_epoch, generation, review_id]).encode("utf-8")).hexdigest()
    try:
        with transaction(_open_existing_writer(root), immediate=True) as conn:
            _ensure_recovery_schema(conn)
            prior = _request_receipt(conn, subject=subject, request_id=request_id,
                                     command="rearm", meaning=meaning)
            if prior is not None:
                return _state_from_row(prior), True
            previous = _current(conn)
            _require_current_stop(conn, previous, authority_epoch, generation)
            reviewed = conn.execute(
                """SELECT reviewer, observations_digest FROM stop_recovery_reviews WHERE review_id=? AND authority_epoch=?
                   AND generation=? AND state_revision=?""",
                (review_id, authority_epoch, generation, previous.state_revision),
            ).fetchone()
            if (reviewed is None or reviewed["reviewer"] not in trusted_reviewers
                    or not reviewed["observations_digest"]):
                raise StopControlConflict("Adele recovery requires a current verified review")
            _require_reviewable_gateways(conn, previous, required_homes, reviewed["observations_digest"])
            _require_detached_worker_quiescence(root)
            state = StopState(authority_epoch, generation + 1, previous.state_revision + 1,
                              False, previous.engaged_at)
            conn.execute(
                "UPDATE stop_state SET latched=0, generation=?, state_revision=? WHERE singleton=1",
                (state.generation, state.state_revision),
            )
            _save_receipt(conn, subject, request_id, "rearm", meaning, state)
            return state, False
    except (OSError, sqlite3.Error) as exc:
        raise StopStateUnavailable("Unable to record Adele fleet rearm") from exc
