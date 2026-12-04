"""Propose personal focus blocks within supplied working hours and live calendar availability."""

from collections import Counter
from datetime import UTC, datetime, timedelta
from math import ceil


def planning_interval(start, end):
    from hermes_cli.kanban_outlook_sources import _timestamp
    if not isinstance(start, str) or not isinstance(end, str):
        raise ValueError("Supply start and end timestamps with UTC offsets")
    start, end = _timestamp(start), _timestamp(end)
    start = max(start, datetime.now(UTC).astimezone(start.tzinfo))
    if end <= start:
        raise ValueError("Choose working hours with time remaining after the start")
    return start, end


def personal_plan(conn, tenant, start, end, *, live_periods=None):
    from hermes_cli.kanban_attention_calendar import planning_periods
    from hermes_cli.kanban_commitments import briefing
    from hermes_cli.kanban_work_preferences import get_preferences

    if live_periods is None:
        periods, source = planning_periods(conn, tenant, start, end)
    else:
        periods, source = live_periods, {"source": "live_outlook_availability"}
    hours = min(24 * 366, ceil((end - start).total_seconds() / 3600))
    brief = briefing(conn, tenant=tenant, horizon_hours=hours, now=int(start.timestamp()))
    result = propose(start, end, periods, brief, preferences=get_preferences(conn, tenant))
    result["availability"] = source
    return result


def _calendar_windows(start, end, periods):
    boundaries = Counter({start: 0, end: 0})
    for left, right in periods:
        left, right = max(start, left.astimezone(start.tzinfo)), min(end, right.astimezone(start.tzinfo))
        if left < right:
            boundaries[left] += 1
            boundaries[right] -= 1
    free, conflicts = [], []
    previous, active = start, 0
    for boundary in sorted(boundaries):
        if previous < boundary:
            if active == 0:
                free.append((previous, boundary))
            elif active > 1:
                conflicts.append({"start": previous.isoformat(), "end": boundary.isoformat(), "events": active})
        active += boundaries[boundary]
        previous = boundary
    return free, conflicts


def _allocate(free, duration, until, *, earliest=False):
    """Prefer one uninterrupted interval. Split only when the whole task can fit."""
    parts = []
    remaining = duration
    for start, end in free:
        available = min(end, until) - start
        if available <= timedelta():
            continue
        if not earliest and available >= duration:
            return [(start, start + duration)]
        if remaining > timedelta():
            used = min(available, remaining)
            parts.append((start, start + used))
            remaining -= used
            if earliest and not remaining:
                return parts
    return parts if remaining == timedelta() else []


def _capacity_alternatives(item, start, end, due, free, later_parts):
    """Describe a per-task alternative against capacity left by higher-priority work."""
    cutoff = min(due, end)
    minutes = item["estimate_minutes"]
    available = sum((min(right, cutoff) - left for left, right in free if left < cutoff), timedelta())
    retained = min(minutes, available // timedelta(minutes=1))
    result = {"task_id": item["id"], "window_end": end.isoformat(), "due_at": item["due_at"],
              "capacity_cutoff": cutoff.isoformat(), "estimated_minutes": minutes,
              "available_minutes": retained, "shortfall_minutes": minutes - retained}
    if later_parts:
        result["later_finish"] = later_parts[-1][1].isoformat()
    if due <= start:
        result["next_action"] = "renegotiate_overdue_deadline"
    else:
        owner_parts = _allocate(free, timedelta(minutes=retained), cutoff) if retained else []
        result.update(next_action="review_split_or_extend_window", share_minutes=minutes - retained,
                      owner_blocks=[{"start": left.isoformat(), "end": right.isoformat()} for left, right in owner_parts])
    return result


def _inside(free, preferred):
    i = j = 0
    overlap = []
    while i < len(free) and j < len(preferred):
        left, right = free[i]
        start, end = preferred[j]
        if max(left, start) < min(right, end):
            overlap.append((max(left, start), min(right, end)))
        if right <= end:
            i += 1
        else:
            j += 1
    return overlap


def _remaining(free, booked):
    result = []
    i = 0
    for left, right in free:
        while i < len(booked) and booked[i][0] < right:
            start, end = booked[i]
            if left < start:
                result.append((left, start))
            left = end
            i += 1
        if left < right:
            result.append((left, right))
    return result


def _plan(start, end, periods, brief, preferences):
    from hermes_cli.kanban_work_preferences import focus_windows, preference_order

    end = end.astimezone(start.tzinfo)
    free, conflicts = _calendar_windows(start, end, periods)
    windows = focus_windows(start, end, preferences.get("focus"))
    earliest = preferences.get("allocation") == "earliest"
    items = brief["items"]
    if categories := preferences.get("categories"):
        items = sorted(items, key=lambda item: preference_order(item, categories))
    planned, deferred, alternatives = [], [], []
    for item in items:
        row = {"task_id": item["id"], "title": item["title"], "due_at": item["due_at"], "flags": item["flags"]}
        if "needs_source" in item["flags"]:
            deferred.append({**row, "reason": "needs_source"})
            continue
        if "delegated" in item["flags"]:
            deferred.append({**row, "reason": "delegated", "assignee": item["assignee"]})
            continue
        if item["awaiting_reply_from"] or item["status"] not in ("ready", "running"):
            deferred.append({**row, "reason": "awaiting_reply" if item["awaiting_reply_from"] else item["status"]})
            continue
        if not item["estimate_minutes"]:
            deferred.append({**row, "reason": "needs_estimate"})
            continue
        duration = timedelta(minutes=item["estimate_minutes"])
        due = datetime.fromisoformat(item["due_at"]) if item["due_at"] else end
        cutoff = min(due, end)
        preferred = _allocate(_inside(free, windows), duration, cutoff, earliest=earliest) if windows else []
        parts = preferred or _allocate(free, duration, cutoff, earliest=earliest)
        if not parts:
            if due < end:
                parts = _allocate(free, duration, end, earliest=earliest)
            alternatives.append(_capacity_alternatives(item, start, end, due, free, parts))
        if not parts:
            remaining = sum((right - left for left, right in free), timedelta())
            deferred.append({**row, "reason": "insufficient_capacity", "estimate_minutes": item["estimate_minutes"],
                             "remaining_minutes": int(remaining.total_seconds() // 60),
                             "suggestion": "Review delegation or choose additional working hours."})
            continue
        free = _remaining(free, parts)
        planned.append({**row, "misses_deadline": parts[-1][1] > due, "estimate_minutes": item["estimate_minutes"],
                        **({"in_preferred_hours": bool(preferred)} if preferences.get("focus") else {}),
                        "blocks": [{"start": left.isoformat(), "end": right.isoformat()} for left, right in parts]})
    return {"tenant": brief["tenant"], "start": start.isoformat(), "end": end.isoformat(),
            "calendar_overlaps": conflicts, "proposed_work": planned, "deferred": deferred,
            "capacity_alternatives": alternatives,
            "remaining_free": [{"start": left.isoformat(), "end": right.isoformat()} for left, right in free]}


def propose(start, end, periods, brief, *, preferences=None):
    periods = list(periods)
    baseline = _plan(start, end, periods, brief, {})
    if not preferences:
        return baseline
    candidate = _plan(start, end, periods, brief, preferences)
    by_id = {item["task_id"]: item for item in candidate["proposed_work"]}
    protected = []
    for item in baseline["proposed_work"]:
        other = by_id.get(item["task_id"])
        if other is None:
            protected.append(item["task_id"])
        elif other["misses_deadline"]:
            baseline_finish = datetime.fromisoformat(item["blocks"][-1]["end"])
            proposed_finish = datetime.fromisoformat(other["blocks"][-1]["end"])
            if not item["misses_deadline"] or proposed_finish > baseline_finish:
                protected.append(item["task_id"])
    result = baseline if protected else candidate
    result["planning_preferences"] = {"choices": preferences, "applied": not protected, "protected_tasks": protected}
    return result
