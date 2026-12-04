"""Locally scheduled work summaries and urgent attention for an operator's selected board."""

import re
import time

from agent.estop import is_engaged
from hermes_cli import kanban_attention as attention, kanban_db as kb
from hermes_cli.kanban_commitments import _owner, briefing
from hermes_time import now as profile_now


def _dispatch(conn, tenant, hours, at, remind_minutes, emit):
    current = profile_now()
    stamp = int(current.timestamp())
    day = current.date().isoformat()
    scope = (_owner(), tenant or "", at)
    items = briefing(conn, tenant=tenant, horizon_hours=hours, now=stamp, include_suggestions=False)["items"]
    report = attention.feed(conn, tenant, hours, 0, now=stamp, items=items, remind_minutes=remind_minutes)
    presence = report["presence"]
    urgent_tasks = set()
    acknowledged_or_snoozed = set()
    for suggestion in report["suggestions"]:
        if attention.is_urgent(suggestion):
            urgent_tasks.add(suggestion["task_id"])
            if suggestion["deferred_by"] is None and not is_engaged():
                emit({"kind": "work_alert", "as_of": stamp, "tenant": tenant, "suggestion": suggestion})
                attention.record_presentation(conn, tenant, suggestion, presence, stamp)
                if remind_minutes is not None:
                    # Local writes don't bump this connection's data_version.
                    reminder = stamp + remind_minutes * 60
                    boundary = report["next_time_change"]
                    report["next_time_change"] = reminder if boundary is None else min(reminder, boundary)
        if suggestion["deferred_by"] in ("used", "dismiss", "useful", "snooze", "poor-timing"):
            acknowledged_or_snoozed.add(suggestion["task_id"])

    if current.strftime("%H:%M") >= at and presence == "available" and not is_engaged():
        last = conn.execute("SELECT last_day FROM work_briefing_delivery WHERE owner=? AND tenant=? AND local_time=?",
                            scope).fetchone()
        if last is None or last["last_day"] < day:
            ordinary = [{"task_id": item["id"], "title": item["title"], "due_at": item["due_at"],
                         "estimate_minutes": item["estimate_minutes"], "flags": item["flags"]}
                        for item in items if item["has_source"] and item["id"] not in urgent_tasks
                        and item["id"] not in acknowledged_or_snoozed]
            emit({"kind": "work_digest", "day": day, "local_time": at, "as_of": stamp, "tenant": tenant,
                  "items": ordinary})
            conn.execute("INSERT INTO work_briefing_delivery(owner,tenant,local_time,last_day) VALUES(?,?,?,?) "
                         "ON CONFLICT(owner,tenant,local_time) DO UPDATE SET last_day=excluded.last_day",
                         (*scope, day))
    return report["next_time_change"]


def watch(conn, tenant, hours, at, interval, emit, *, remind_minutes=None):
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", at):
        raise ValueError("Choose a briefing time in 24-hour HH:MM format")
    if not 1 <= interval <= 3600:
        raise ValueError("Choose a poll interval between 1 and 3600 seconds")
    if remind_minutes is not None and remind_minutes < 1:
        raise ValueError("Choose a positive reminder interval in minutes")
    observed = boundary = None
    while not is_engaged():
        current = profile_now()
        # Wall-clock comparisons survive missing and repeated minutes at DST changes.
        snapshot = (conn.execute("PRAGMA data_version").fetchone()[0], current.date(),
                    current.strftime("%H:%M") >= at)
        if snapshot != observed or (boundary is not None and current.timestamp() >= boundary):
            with kb.write_txn(conn):
                if is_engaged():
                    return
                boundary = _dispatch(conn, tenant, hours, at, remind_minutes, emit)
            observed = snapshot
        # Check at the next minute boundary even when board polling is infrequent.
        current_seconds = time.time()
        delay = min(interval, 60 - current_seconds % 60)
        if boundary is not None:
            delay = min(delay, max(0, boundary - current_seconds))
        time.sleep(delay)
