"""Propose personal focus blocks within supplied working hours and live calendar availability."""

from collections import Counter
from datetime import datetime, timedelta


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


def _allocate(free, duration, until):
    """Prefer one uninterrupted interval. Split only when the whole task can fit."""
    parts = []
    remaining = duration
    for start, end in free:
        available = min(end, until) - start
        if available <= timedelta():
            continue
        if available >= duration:
            return [(start, start + duration)]
        if remaining > timedelta():
            used = min(available, remaining)
            parts.append((start, start + used))
            remaining -= used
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


def propose(start, end, periods, brief):
    end = end.astimezone(start.tzinfo)
    free, conflicts = _calendar_windows(start, end, periods)
    planned, deferred, alternatives = [], [], []
    for item in brief["items"]:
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
        parts = _allocate(free, duration, min(due, end))
        if not parts:
            if due < end:
                parts = _allocate(free, duration, end)
            alternatives.append(_capacity_alternatives(item, start, end, due, free, parts))
        if not parts:
            remaining = sum((right - left for left, right in free), timedelta())
            deferred.append({**row, "reason": "insufficient_capacity", "estimate_minutes": item["estimate_minutes"],
                             "remaining_minutes": int(remaining.total_seconds() // 60),
                             "suggestion": "Review delegation or choose additional working hours."})
            continue
        used = dict(parts)
        free = [(used.get(left, left), right) for left, right in free if used.get(left, left) < right]
        planned.append({**row, "misses_deadline": parts[-1][1] > due, "estimate_minutes": item["estimate_minutes"],
                        "blocks": [{"start": left.isoformat(), "end": right.isoformat()} for left, right in parts]})
    return {"tenant": brief["tenant"], "start": start.isoformat(), "end": end.isoformat(),
            "calendar_overlaps": conflicts, "proposed_work": planned, "deferred": deferred,
            "capacity_alternatives": alternatives,
            "remaining_free": [{"start": left.isoformat(), "end": right.isoformat()} for left, right in free]}
