"""Explicit focus hours and scheduling choices for a personal work plan."""

from datetime import UTC, datetime, time, timedelta
import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import CATEGORIES, _owner


def get_preferences(conn, tenant):
    row = conn.execute("SELECT preferences FROM work_plan_preferences WHERE owner=? AND tenant=?",
                       (_owner(), tenant or "")).fetchone()
    return json.loads(row[0]) if row else {}


def _clock(value):
    try:
        parsed = time.fromisoformat(value)
        if value == parsed.strftime("%H:%M"):
            return value
    except (TypeError, ValueError):
        pass
    raise ValueError("Specify local focus hours as HH:MM in 24-hour time")


def configure(conn, tenant, *, focus=None, zone=None, categories=None, allocation=None, clear=False):
    update = {}
    if focus is not None or zone is not None:
        if not focus or len(focus) != 2 or not zone:
            raise ValueError("Set a focus start, end and IANA time zone together")
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("Choose an available IANA time zone") from exc
        start, end = map(_clock, focus)
        if end <= start:
            raise ValueError("Choose focus hours that finish later on the same local day")
        update["focus"] = {"start": start, "end": end, "zone": zone}
    if categories is not None:
        if not categories or len(set(categories)) != len(categories) or any(c not in CATEGORIES for c in categories):
            raise ValueError("Choose distinct personal commitment categories in preferred order")
        update["categories"] = list(categories)
    if allocation is not None:
        if allocation not in ("uninterrupted", "earliest"):
            raise ValueError("Choose uninterrupted or earliest allocation")
        update["allocation"] = allocation
    if clear and update:
        raise ValueError("Clear saved preferences or set new choices in a separate request")
    if not clear and not update:
        return get_preferences(conn, tenant)
    with kb.write_txn(conn):
        if clear:
            conn.execute("DELETE FROM work_plan_preferences WHERE owner=? AND tenant=?", (_owner(), tenant or ""))
            return {}
        result = {**get_preferences(conn, tenant), **update}
        conn.execute("INSERT INTO work_plan_preferences VALUES(?,?,?) ON CONFLICT(owner,tenant) "
                     "DO UPDATE SET preferences=excluded.preferences", (_owner(), tenant or "", json.dumps(result)))
        return result


def _boundary(day, clock, zone):
    wall = datetime.combine(day, time.fromisoformat(clock))
    instants = set()
    for fold in (0, 1):
        instant = wall.replace(tzinfo=zone, fold=fold).astimezone(UTC)
        if instant.astimezone(zone).replace(tzinfo=None) == wall:
            instants.add(instant)
    return next(iter(instants)) if len(instants) == 1 else None


def focus_windows(start, end, focus):
    if not focus:
        return []
    zone = ZoneInfo(focus["zone"])
    day, last = start.astimezone(zone).date(), end.astimezone(zone).date()
    windows = []
    while day <= last:
        left = _boundary(day, focus["start"], zone)
        right = _boundary(day, focus["end"], zone)
        if left is not None and right is not None and max(start, left) < min(end, right):
            windows.append((max(start, left).astimezone(start.tzinfo), min(end, right).astimezone(start.tzinfo)))
        if day == last:
            break
        day += timedelta(days=1)
    return windows


def preference_order(item, categories):
    flags = item["flags"]
    risk = next((i for i, flag in enumerate(("overdue", "insufficient_time", "due_soon")) if flag in flags), 3)
    category = item["category"]
    return (risk, -item["importance"], -item["urgency"], item["due_at"] or "9999",
            categories.index(category) if category in categories else len(categories))
