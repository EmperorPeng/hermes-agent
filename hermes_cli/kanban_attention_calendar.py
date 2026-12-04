"""Store a finite operator-selected calendar window as presence intervals."""

import json
import time
from datetime import datetime, timezone

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _owner


def _snapshot(conn, scope):
    return conn.execute("SELECT * FROM work_attention_calendars WHERE owner=? AND tenant=?", scope).fetchone()


def clear(conn, tenant):
    scope = (_owner(), tenant or "")
    with kb.write_txn(conn):
        # Preserve only a generation so an overlapping fetch cannot undo the clear.
        conn.execute("INSERT INTO work_attention_calendars(owner,tenant,revision) VALUES(?,?,1) "
                     "ON CONFLICT(owner,tenant) DO UPDATE SET revision=revision+1,mailbox_id=NULL,"
                     "observed_at=NULL,until_at=NULL,periods=NULL,use_for_planning=0", scope)
    return {"tenant": tenant, "calendar": "cleared"}


def refresh(conn, tenant, until, graph, *, for_planning=False):
    from hermes_cli.kanban_outlook_sources import OutlookSources

    scope = (_owner(), tenant or "")
    start = datetime.now(timezone.utc)
    if until <= start:
        raise ValueError("Choose an end time in the future")
    prior = _snapshot(conn, scope)
    revision = prior["revision"] if prior else 0
    outlook = OutlookSources(graph)
    if prior and prior["mailbox_id"] and prior["mailbox_id"] != outlook.mailbox_id:
        raise ValueError("Clear the saved calendar before switching mailboxes")
    periods = sorted(set(outlook.attention_periods(start, until)))
    expires = int(until.timestamp())
    with kb.write_txn(conn):
        current = _snapshot(conn, scope)
        if (current["revision"] if current else 0) != revision:
            raise ValueError("Calendar settings changed during refresh. Select the calendar window again.")
        if expires <= int(time.time()):
            raise ValueError("The selected calendar window elapsed during refresh")
        conn.execute("INSERT INTO work_attention_calendars(owner,tenant,revision,mailbox_id,observed_at,until_at,periods,use_for_planning) "
                     "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(owner,tenant) DO UPDATE SET revision=excluded.revision,"
                     "mailbox_id=excluded.mailbox_id,observed_at=excluded.observed_at,until_at=excluded.until_at,"
                     "periods=excluded.periods,use_for_planning=excluded.use_for_planning",
                     (*scope, revision+1, outlook.mailbox_id, int(start.timestamp()), expires, json.dumps(periods), int(for_planning)))
    return {"tenant": tenant, "calendar": "refreshed", "intervals": len(periods), "until": expires, "for_planning": for_planning}


def planning_periods(conn, tenant, start, end):
    row = _snapshot(conn, (_owner(), tenant or ""))
    if (not row or not row["use_for_planning"] or row["until_at"] is None or row["observed_at"] is None
            or not row["observed_at"] <= start.timestamp() < end.timestamp() <= row["until_at"]):
        raise ValueError("Refresh work-attention-calendar with --for-planning for the full requested interval")
    periods = [(datetime.fromtimestamp(left, timezone.utc), datetime.fromtimestamp(right, timezone.utc))
               for left, right, _ in json.loads(row["periods"])]
    return periods, {"source": "saved_outlook_availability", "observed_at": row["observed_at"],
                     "until": row["until_at"], "revision": row["revision"]}


def calendar_presence(conn, scope, now):
    row = _snapshot(conn, scope)
    if not row or row["until_at"] is None or not row["observed_at"] <= now < row["until_at"]:
        return "available", "default", None
    active = set()
    next_change = row["until_at"]
    for start, end, mode in json.loads(row["periods"]):
        if start <= now < end:
            active.add(mode)
            next_change = min(next_change, end)
        elif start > now:
            next_change = min(next_change, start)
    mode = next((value for value in ("away", "meeting", "busy") if value in active), "available")
    return mode, "outlook", next_change
