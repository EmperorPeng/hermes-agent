"""Durable, single-use authorization for reviewed memory and skill writes."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass

from approval.intent_journal import open_intent_journal
from hermes_cli.sqlite_util import transaction
from hermes_constants import get_hermes_home


class StagedIntentError(ValueError):
    """The proposal needs a new review or its effect has already been attempted."""


@dataclass(frozen=True)
class ReviewedWrite:
    base: str
    fleet_version: str | None
    expires_at: float
    observations: dict | None = None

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
    return open_intent_journal(_schema)


def _schema(conn):
    from approval.preference_formation import schema as preference_schema
    preference_schema(conn)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS staged_task_states (
            approval_key TEXT PRIMARY KEY, proposal TEXT NOT NULL, fingerprint TEXT NOT NULL,
            state TEXT NOT NULL, expires_at REAL, updated_at REAL NOT NULL
        )
    """)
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


@contextmanager
def staging_task(record):
    from approval.dispatch_journal import current_tool_identity
    from approval.task_status import record_task

    subsystem = record["subsystem"]
    tool = {"memory": "memory", "skills": "skill_manage"}.get(subsystem)
    identity = current_tool_identity(tool) if tool else None
    scope = _scope(subsystem, record["id"])
    if identity is None or identity.profile != scope[0]:
        yield
        return
    key = digest(scope)
    # Reserve attribution before publishing the JSON file. Neither the payload nor
    # the review token belongs in the task listing. A crash leaves a distinguishable
    # provisional state; reviewing the exact file can advance it.
    with transaction(_connect(), immediate=True) as conn:
        record_task(conn, identity, "", tool, staged_key=key)
        conn.execute("INSERT INTO staged_task_states VALUES (?,?,?,'staging',NULL,?)",
                     (key, record["id"], digest(record), time.time()))
    yield
    with transaction(_connect(), immediate=True) as conn:
        conn.execute("UPDATE staged_task_states SET state='pending',updated_at=? "
                     "WHERE approval_key=? AND state='staging'", (time.time(), key))


def _task_decision(conn, scope, state, expires_at=None):
    conn.execute("UPDATE staged_task_states SET state=?,expires_at=?,updated_at=? WHERE approval_key=?",
                 (state, expires_at, time.time(), digest(scope)))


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
        _require_formed(conn, scope, record, base)
        if read_pending(subsystem, record["id"]) != record:
            raise StagedIntentError("The proposal changed while being reviewed. Open it again.")
        indexed = conn.execute("SELECT fingerprint,state FROM staged_task_states WHERE approval_key=?",
                               (digest(scope),)).fetchone()
        if indexed and (indexed["fingerprint"] != fingerprint or indexed["state"] == "denied"):
            raise StagedIntentError("This proposal no longer matches the original task or has been rejected.")
        now = time.time()
        conn.execute("DELETE FROM reviews WHERE expires_at<=?", (now,))
        conn.execute(
            """INSERT OR REPLACE INTO reviews
               (profile, subsystem, proposal, reviewer, token, digest, base, fleet_version, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (*scope, reviewer, token, fingerprint, base, fleet_version, now + ttl),
        )
        latest = conn.execute("SELECT MAX(expires_at) FROM reviews WHERE profile=? AND subsystem=? AND proposal=?",
                              scope).fetchone()[0]
        _task_decision(conn, scope, "awaiting_decision", latest)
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
        observations = _require_formed(conn, scope, record, review["base"])
        if observations:
            conn.executemany("INSERT INTO preference_claims(profile, entry, proposal) VALUES (?,?,?)",
                             [(scope[0], entry, proposal) for entry in observations])
        conn.execute(
            """INSERT INTO attempts (profile, subsystem, proposal, reviewer, digest, state, updated_at)
               VALUES (?, ?, ?, ?, ?, 'applying', ?)""",
            (*scope, reviewer, review["digest"], time.time()),
        )
        conn.execute("DELETE FROM reviews WHERE profile=? AND subsystem=? AND proposal=?", scope)
        _task_decision(conn, scope, "applying")
    return record, ReviewedWrite(review["base"], review["fleet_version"], review["expires_at"], observations)


def finish(subsystem: str, proposal: str, *, applied: bool) -> None:
    with transaction(_connect(), immediate=True) as conn:
        scope = _scope(subsystem, proposal)
        state = "applied" if applied else "refused"
        changed = conn.execute(
            """UPDATE attempts SET state=?, updated_at=?
               WHERE profile=? AND subsystem=? AND proposal=? AND state='applying'""",
            (state, time.time(), *scope),
        )
        if changed.rowcount:
            _task_decision(conn, scope, state)
            if subsystem == "memory":
                conn.execute("DELETE FROM preference_claims WHERE profile=? AND proposal=?", (scope[0], proposal))


def _formation(subsystem, record):
    if subsystem == "memory" and record and record.get("origin") == "background_review":
        payload = record["payload"]
        if payload.get("target") == "user":
            return payload.get("formation")
    return None


def _require_formed(conn, scope, record, base):
    from approval.preference_formation import assess
    formation = _formation(scope[1], record)
    if formation:
        ready, detail, observations = assess(conn, scope[0], base, formation)
        if not ready:
            raise StagedIntentError(f"Waiting for repeated observations before profile promotion.\n{detail}")
        return observations


def reject(subsystem: str, proposal: str, *, discard_pending) -> bool:
    scope = _scope(subsystem, proposal)
    with transaction(_connect(), immediate=True) as conn:
        row = _attempt(conn, scope)
        if row is not None and row["state"] == "applying":
            _check_unclaimed(conn, scope)
        indexed = conn.execute("SELECT 1 FROM staged_task_states WHERE approval_key=?",
                               (digest(scope),)).fetchone()
        from approval.write_approval import get_pending
        formation = _formation(subsystem, get_pending(subsystem, proposal))
        if indexed or formation:
            from approval.write_approval import _pending_path

            if not _pending_path(subsystem, proposal).is_file():
                return False
        elif not discard_pending(subsystem, proposal):
            return False
        conn.execute("DELETE FROM reviews WHERE profile=? AND subsystem=? AND proposal=?", scope)
        if row is None:
            _task_decision(conn, scope, "denied")
        if formation and (row is None or row["state"] == "refused"):
            from approval.preference_formation import reject as reject_preference
            reject_preference(conn, scope[0], formation)
    # Persist an indexed refusal before removing the proposal. A crash between
    # the two leaves a discardable file, but no review can authorize it again.
    return discard_pending(subsystem, proposal) if indexed or formation else True
