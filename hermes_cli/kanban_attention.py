"""Local attention feed for personal commitments, scoped to a board, profile and tenant."""

import hashlib
import json
import time

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _due, _owner, briefing


PRESENCE = ("auto", "available", "focus", "meeting", "away")
REACTIONS = ("useful", "used", "dismiss", "snooze", "poor-timing")
MESSAGES = {
    "overdue": "마감이 지났습니다. 업무 상태와 남은 일을 확인해 주세요.",
    "insufficient_time": "마감까지 남은 시간이 예상 소요시간보다 짧습니다. 일정 조정이나 분담을 검토해 주세요.",
    "awaiting_approval": "검토할 결과물이 있습니다. 업무 카드에서 승인 요청을 확인해 주세요.",
    "due_soon": "이 업무의 마감이 다가옵니다.",
}


def _future(value, now):
    moment = _due(value)
    if moment is not None and moment <= now:
        raise ValueError("Choose a future time including its UTC offset")
    return moment


def set_presence(conn, tenant, mode, until):
    if mode not in PRESENCE or (mode == "auto" and until is not None):
        raise ValueError("Choose a supported presence mode; auto has no expiry")
    expires = _future(until, int(time.time()))
    with kb.write_txn(conn, allow_nested=True):
        conn.execute("INSERT INTO work_attention_presence(owner,tenant,mode,until_at) VALUES(?,?,?,?) "
                     "ON CONFLICT(owner,tenant) DO UPDATE SET mode=excluded.mode,until_at=excluded.until_at",
                     (_owner(), tenant or "", mode, expires))
    return {"presence": mode, "until": expires}


def _suggestion(conn, item, reason):
    if reason == "awaiting_approval":
        revision = conn.execute("SELECT MAX(id) FROM task_events WHERE task_id=? AND kind='review_requested'",
                                (item["id"],)).fetchone()[0]
        basis = ["approval", revision]
    else:
        basis = ["deadline", item["due_at"]]
    key = hashlib.sha256(json.dumps([item["id"], *basis]).encode()).hexdigest()
    return {"task_id": item["id"], "key": key, "title": item["title"], "reason": reason,
            "message": MESSAGES[reason], "due_at": item["due_at"], "estimate_minutes": item["estimate_minutes"],
            "importance": item["importance"], "basis": basis}


def is_urgent(suggestion):
    return suggestion["reason"] == "awaiting_approval" or (
        suggestion["importance"] == 3 and suggestion["reason"] in ("overdue", "insufficient_time")
    )


def _deferred_by(recorded, suggestion, mode, gap_active, now, repeat_at=None):
    if recorded:
        if recorded["reaction"] in ("used", "dismiss", "useful"):
            return recorded["reaction"]
        if recorded["resume_at"] is not None and recorded["resume_at"] > now:
            return recorded["reaction"]
        if (recorded["shown_stage"] == suggestion["reason"] and recorded["resume_at"] is None
                and (repeat_at is None or now < repeat_at)):
            return "already_shown"
    if mode in ("meeting", "away", "busy"):
        return mode
    if mode == "focus" and not (suggestion["importance"] == 3 and suggestion["reason"] in ("overdue", "insufficient_time")):
        return "focus"
    return "minimum_interval" if gap_active else None


def presence_snapshot(conn, scope, now):
    """Read the effective intervention mode without fetching personal work or a calendar."""
    from hermes_cli.kanban_attention_calendar import calendar_presence

    pref = conn.execute("SELECT mode,until_at FROM work_attention_presence WHERE owner=? AND tenant=?", scope).fetchone()
    if pref and pref["mode"] != "auto" and (pref["until_at"] is None or pref["until_at"] > now):
        mode, origin, transition = pref["mode"], "operator", pref["until_at"]
    else:
        mode, origin, transition = calendar_presence(conn, scope, now)
    return {"mode": mode, "source": origin, "as_of": now, "next_change": transition,
            "configured": pref["mode"] if pref else "auto", "configured_until": pref["until_at"] if pref else None}


def feed(conn, tenant, hours, gap_minutes, *, now=None, items=None, remind_minutes=None):
    now = int(time.time()) if now is None else now
    if not 0 <= gap_minutes <= 1440:
        raise ValueError("Choose a notification interval between 0 and 1440 minutes")
    scope = (_owner(), tenant or "")
    presence = presence_snapshot(conn, scope, now)
    mode, origin, transition = presence["mode"], presence["source"], presence["next_change"]
    last = conn.execute("SELECT MAX(shown_at) FROM work_attention_responses WHERE owner=? AND tenant=?", scope).fetchone()[0]
    changes = [transition] if transition is not None else []
    if last is not None:
        changes.append(last + gap_minutes * 60)
    results = []
    if items is None:
        items = briefing(conn, tenant=tenant, horizon_hours=hours, now=now, include_suggestions=False)["items"]
    for item in items:
        if not item["has_source"]:
            continue
        due = _due(item["due_at"])
        if due is not None:
            changes.extend((due - hours * 3600, due + 1))
            if item["estimate_minutes"]:
                changes.append(due - item["estimate_minutes"] * 60 + 1)
        for reason in MESSAGES:
            if reason not in item["flags"] or (reason == "due_soon" and "insufficient_time" in item["flags"]):
                continue
            suggestion = _suggestion(conn, item, reason)
            recorded = conn.execute("SELECT shown_stage,shown_at,reaction,resume_at FROM work_attention_responses WHERE "
                                    "owner=? AND tenant=? AND task_id=? AND suggestion_key=?",
                                    (*scope, item["id"], suggestion["key"])).fetchone()
            if recorded and recorded["resume_at"] is not None:
                changes.append(recorded["resume_at"])
            repeat_at = None
            if (remind_minutes is not None and is_urgent(suggestion) and recorded
                    and recorded["shown_at"] is not None and recorded["shown_stage"] == reason):
                repeat_at = recorded["shown_at"] + remind_minutes * 60
                changes.append(repeat_at)
            suggestion["deferred_by"] = _deferred_by(recorded, suggestion, mode,
                                                     last is not None and now < last + gap_minutes * 60, now, repeat_at)
            results.append(suggestion)
    return {"presence": mode, "presence_source": origin, "tenant": tenant, "as_of": now, "suggestions": results,
            "next_time_change": min((t for t in changes if t > now), default=None)}


def explain(conn, item, tenant, hours, now, key):
    scope = (_owner(), tenant or "", item["id"])
    report = feed(conn, tenant, hours, 0, now=now, items=[item])
    where = " AND suggestion_key=?" if key is not None else ""
    shown = conn.execute(
        "SELECT suggestion_key,reason,presence,recorded_at FROM work_attention_events "
        "WHERE owner=? AND tenant=? AND task_id=? AND interaction='shown'" + where + " ORDER BY id DESC LIMIT 1",
        (*scope, key) if key is not None else scope,
    ).fetchone()
    due = _due(item["due_at"])
    return {"state": "available", "task_id": item["id"], "as_of": now, "title": item["title"],
            "horizon_hours": hours, "due_at": item["due_at"], "seconds_to_deadline": due - now if due is not None else None,
            "estimate_minutes": item["estimate_minutes"], "importance": item["importance"], "urgency": item["urgency"],
            "flags": item["flags"], "presence": report["presence"], "presence_source": report["presence_source"],
            "current_reasons": [{"key": s["key"], "reason": s["reason"], "message": s["message"],
                                 "urgent": is_urgent(s)} for s in report["suggestions"] if key is None or key == s["key"]],
            "last_recorded_presentation": dict(shown) if shown else None}


def respond(conn, tenant, task_id, key, reaction, until):
    from hermes_cli.kanban_commitments import detail

    now = int(time.time())
    resumes = _future(until, now)
    if reaction not in REACTIONS or (reaction in ("snooze", "poor-timing")) != (resumes is not None):
        raise ValueError("Give an --until time for snooze or poor-timing only")
    with kb.write_txn(conn):
        if detail(conn, task_id, tenant)["status"] in ("done", "archived"):
            raise ValueError("Feedback for a closed task has been summarized")
        scope = (_owner(), tenant or "", task_id, key)
        prior = conn.execute("SELECT reaction,resume_at FROM work_attention_responses WHERE owner=? AND tenant=? AND task_id=? "
                             "AND suggestion_key=?", scope).fetchone()
        presentation = conn.execute("SELECT reason,presence FROM work_attention_events WHERE owner=? AND tenant=? "
                                    "AND task_id=? AND suggestion_key=? AND interaction='shown' ORDER BY id DESC LIMIT 1",
                                    scope).fetchone()
        reason = mode = None
        if presentation:
            reason, mode = presentation["reason"], presentation["presence"]
        else:
            current = feed(conn, tenant, 366 * 24, 0)
            item = next((s for s in current["suggestions"] if s["task_id"] == task_id and s["key"] == key), None)
            if not item and not prior:
                raise ValueError("The suggestion no longer belongs to this task")
            reason = item["reason"] if item else None
            # Reading a snapshot is not evidence that the watch presented it.
        if not prior or (prior["reaction"], prior["resume_at"]) != (reaction, resumes):
            _event(conn, scope, reaction, reason, mode, now)
        conn.execute("INSERT INTO work_attention_responses(owner,tenant,task_id,suggestion_key,reaction,resume_at) "
                     "VALUES(?,?,?,?,?,?) ON CONFLICT(owner,tenant,task_id,suggestion_key) DO UPDATE SET "
                     "reaction=excluded.reaction,resume_at=excluded.resume_at", (*scope, reaction, resumes))
    return {"task_id": task_id, "key": key, "reaction": reaction, "resume_at": resumes}


def _event(conn, scope, interaction, reason, mode, now):
    conn.execute("INSERT INTO work_attention_events(owner,tenant,task_id,suggestion_key,interaction,reason,"
                 "presence,recorded_at) VALUES(?,?,?,?,?,?,?,?)", (*scope, interaction, reason, mode, now))


def report(conn, tenant, days):
    if not 1 <= days <= 366:
        raise ValueError("Choose a report window from 1 to 366 days")
    now = int(time.time())
    # Completed tasks retain UTC-day counts, so both sets use the same day boundaries.
    since = (now // 86400 - days + 1) * 86400
    rows = conn.execute("SELECT interaction,reason,presence,COUNT(*) AS events,"
                        "COUNT(DISTINCT suggestion_key) AS distinct_suggestions FROM work_attention_events "
                        "WHERE owner=? AND tenant=? AND recorded_at BETWEEN ? AND ? "
                        "GROUP BY interaction,reason,presence ORDER BY interaction,reason,presence",
                        (_owner(), tenant or "", since, now))
    groups = [dict(row) for row in rows]
    closed = conn.execute("SELECT interaction,NULLIF(reason,'') AS reason,NULLIF(presence,'') AS presence,"
                          "SUM(event_count) AS events FROM work_attention_daily "
                          "WHERE owner=? AND tenant=? AND day BETWEEN ? AND ? "
                          "GROUP BY interaction,reason,presence ORDER BY interaction,reason,presence",
                          (_owner(), tenant or "", since, now))
    return {"tenant": tenant, "since": since, "as_of": now, "groups": groups,
            "summarized_groups": [dict(row) for row in closed]}


def record_presentation(conn, tenant, item, presence, shown_at):
    scope = (_owner(), tenant or "", item["task_id"], item["key"])
    conn.execute("INSERT INTO work_attention_responses(owner,tenant,task_id,suggestion_key,shown_stage,shown_at) "
                 "VALUES(?,?,?,?,?,?) ON CONFLICT(owner,tenant,task_id,suggestion_key) DO UPDATE SET "
                 "shown_stage=excluded.shown_stage,shown_at=excluded.shown_at,resume_at=NULL",
                 (*scope, item["reason"], shown_at))
    _event(conn, scope, "shown", item["reason"], presence, shown_at)


def watch(conn, tenant, hours, gap_minutes, interval, emit):
    """Serialize concurrent watchers and record a presentation only after stdout flushes."""
    from agent.estop import is_engaged
    if not 1 <= interval <= 3600:
        raise ValueError("Choose a poll interval between 1 and 3600 seconds")
    previous_version = next_change = None
    while not is_engaged():
        version = conn.execute("PRAGMA data_version").fetchone()[0]
        now = time.time()
        if version != previous_version or (next_change is not None and next_change <= now):
            previous_version = version
            report = feed(conn, tenant, hours, gap_minutes)
            next_change = report["next_time_change"]
            if any(s["deferred_by"] is None for s in report["suggestions"]):
                with kb.write_txn(conn):
                    report = feed(conn, tenant, hours, gap_minutes)
                    first = next((s for s in report["suggestions"] if s["deferred_by"] is None), None)
                    if first and not is_engaged():
                        emit(first)
                        shown_at = int(time.time())
                        record_presentation(conn, tenant, first, report["presence"], shown_at)
                # Local writes do not increment this connection's data_version.
                previous_version = None
        delay = interval if next_change is None else min(interval, max(0, next_change - time.time()))
        time.sleep(delay)
