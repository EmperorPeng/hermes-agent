"""Durable effect records for Portal connector account removal."""

from __future__ import annotations

import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from approval.dispatch_journal import digest, encode
from approval.intent_journal import open_intent_journal, read_intent_journal
from hermes_cli.sqlite_util import transaction


class ConnectorEffectError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ConnectorRemoval:
    effect_id: str
    connector: str
    verification: str | None = None


def fingerprint(*parts: str) -> str:
    return digest(encode(parts))


def _schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS connector_disconnect_effects (
            effect_key TEXT PRIMARY KEY,
            effect_id TEXT NOT NULL UNIQUE,
            authority TEXT NOT NULL,
            connector TEXT NOT NULL,
            account_version TEXT NOT NULL,
            state TEXT NOT NULL CHECK (
                state IN ('dispatching', 'outcome_unknown', 'removed', 'verified_absent')
            ),
            started_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            evidence_digest TEXT
        )
    """)


@contextmanager
def _journal(*, immediate: bool = True):
    try:
        with transaction(open_intent_journal(_schema), immediate=immediate) as conn:
            yield conn
    except (sqlite3.Error, OSError) as exc:
        raise ConnectorEffectError(
            "connector_effect_journal_unavailable", "The connector removal journal is unavailable."
        ) from exc


def current_removal_id(key: str) -> str | None:
    with _journal(immediate=False) as conn:
        row = conn.execute(
            "SELECT effect_id FROM connector_disconnect_effects WHERE effect_key=?", (key,)
        ).fetchone()
        return row["effect_id"] if row else None


def reserve_removal(
    key: str, authority: str, *, connector: str | None, account_version: str | None,
    expected_version: str | None, observed_effect_id: str | None, inventory_receipt: str,
) -> ConnectorRemoval | None:
    """Claim a new DELETE or reconcile a previous claim using an authenticated inventory."""
    with _journal() as conn:
        row = conn.execute(
            "SELECT * FROM connector_disconnect_effects WHERE effect_key=?", (key,)
        ).fetchone()
        if row is None:
            if connector is None:
                return None
            if expected_version is not None and account_version != expected_version:
                raise ConnectorEffectError("connector_effect_conflict", "The selected connector account changed.")
            effect_id = uuid.uuid4().hex
            now = time.time()
            conn.execute(
                """INSERT INTO connector_disconnect_effects
                   (effect_key, effect_id, authority, connector, account_version, state, started_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, 'dispatching', ?, ?)""",
                (key, effect_id, authority, connector, account_version, now, now),
            )
            return ConnectorRemoval(effect_id, connector)

        if authority != row["authority"] or (
            expected_version is not None and expected_version != row["account_version"]
        ):
            raise ConnectorEffectError(
                "connector_effect_conflict", "The earlier connector removal used a different account or authorization."
            )
        # The inventory must have been requested after this exact claim was committed.
        if observed_effect_id != row["effect_id"] or account_version is not None:
            if account_version is not None and (
                account_version != row["account_version"] or row["state"] in ("removed", "verified_absent")
            ):
                raise ConnectorEffectError(
                    "connector_effect_conflict", "The connector connection ID is present with conflicting removal evidence."
                )
            raise ConnectorEffectError(
                "connector_effect_outcome_unknown",
                f"The connector removal outcome is unknown. Effect ID {row['effect_id']}.",
            )
        if row["state"] == "removed":
            return ConnectorRemoval(row["effect_id"], row["connector"], "service_receipt")
        if row["state"] != "verified_absent":
            conn.execute(
                """UPDATE connector_disconnect_effects
                   SET state='verified_absent', updated_at=?, evidence_digest=?
                   WHERE effect_id=?""",
                (time.time(), inventory_receipt, row["effect_id"]),
            )
        return ConnectorRemoval(row["effect_id"], row["connector"], "account_absent")


def finish_removal(effect_id: str, *, receipt: str | None = None) -> None:
    with _journal() as conn:
        if receipt is None:
            conn.execute(
                """UPDATE connector_disconnect_effects SET state='outcome_unknown', updated_at=?
                   WHERE effect_id=? AND state='dispatching'""",
                (time.time(), effect_id),
            )
        else:
            changed = conn.execute(
                """UPDATE connector_disconnect_effects SET state='removed', updated_at=?, evidence_digest=?
                   WHERE effect_id=? AND state IN ('dispatching', 'verified_absent')""",
                (time.time(), receipt, effect_id),
            )
            if changed.rowcount != 1:
                raise ConnectorEffectError(
                    "connector_effect_outcome_unknown", "The connector service receipt could not be recorded."
                )


def release_unstarted_removal(effect_id: str) -> None:
    with _journal() as conn:
        conn.execute(
            "DELETE FROM connector_disconnect_effects WHERE effect_id=? AND state='dispatching'", (effect_id,)
        )


def read_pending_connector_removals(root: Path) -> dict:
    try:
        conn = read_intent_journal(root)
        if conn is not None:
            with closing(conn):
                if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='connector_disconnect_effects'"
                ).fetchone() is not None:
                    pending = "state IN ('dispatching', 'outcome_unknown')"
                    count = conn.execute(
                        f"SELECT COUNT(*) FROM connector_disconnect_effects WHERE {pending}"
                    ).fetchone()[0]
                    rows = conn.execute(
                        f"""SELECT effect_id, connector, state, updated_at FROM connector_disconnect_effects
                            WHERE {pending} ORDER BY updated_at DESC LIMIT 25"""
                    ).fetchall()
                    return {"count": count, "items": [dict(row) for row in rows]}
    except (sqlite3.Error, OSError):
        return {"error": "connector_effect_journal_unavailable"}
    return {"count": 0, "items": []}
