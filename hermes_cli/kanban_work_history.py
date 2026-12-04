"""Read historical measurements from commitments in a selected board/profile/tenant."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
from statistics import median

from hermes_cli import kanban_db as kb


def covered_seconds(intervals):
    seconds, covered = 0, None
    for start, end in sorted(intervals):
        seconds += max(0, end - (max(start, covered) if covered is not None else start))
        covered = end if covered is None else max(covered, end)
    return seconds


def _lead_time(created, completed):
    start, end = kb._to_epoch(created), kb._to_epoch(completed)
    return end - start if start is not None and end is not None and end >= start else None


def card_measurements(conn, task_id, owner, tenant):
    row = conn.execute(
        "SELECT t.created_at,t.completed_at,t.status,c.estimate_minutes FROM task_commitments c "
        "JOIN tasks t ON c.task_id=t.id WHERE t.id=? AND c.owner=? AND COALESCE(t.tenant,'')=?",
        (task_id, owner, tenant or ""),
    ).fetchone()
    if not row:
        raise ValueError("Personal task not found in the selected profile and tenant")
    runs = conn.execute("SELECT started_at,ended_at FROM task_runs WHERE task_id=? AND claim_lock IS NOT NULL "
                        "AND ended_at IS NOT NULL", (task_id,))
    intervals = []
    for run in runs:
        start, end = kb._to_epoch(run["started_at"]), kb._to_epoch(run["ended_at"])
        if start is not None and end is not None and end >= start:
            intervals.append((start, end))
    investigation = []
    for start, end in conn.execute(
        "SELECT json_extract(payload,'$.started_at'),json_extract(payload,'$.ended_at') "
        "FROM task_support_entries WHERE task_id=? AND CASE WHEN json_valid(payload) "
        "THEN json_extract(payload,'$.kind')='attempt' ELSE 0 END", (task_id,),
    ):
        if type(start) is int and type(end) is int and start < end:
            investigation.append((start, end))
    closed = row["status"] in ("done", "archived")
    decision = conn.execute(
        "SELECT e.run_id,e.created_at,json_extract(e.payload,'$.dispatch_selection') FROM task_events e "
        "JOIN task_runs r ON r.id=e.run_id AND r.task_id=e.task_id WHERE e.task_id=? AND e.kind='claimed' "
        "AND CASE WHEN json_valid(e.payload) THEN json_type(e.payload,'$.dispatch_selection')='object' END "
        "ORDER BY e.id DESC LIMIT 1", (task_id,)
    ).fetchone()
    return {"planning_estimate_minutes": row["estimate_minutes"],
            **({"latest_dispatch_selection": {**json.loads(decision[2]), "run_id": decision[0], "claimed_at": decision[1]}}
               if decision else {}),
            "creation_to_completion_seconds": _lead_time(row["created_at"], row["completed_at"]) if closed else None,
            "observed_closed_claims": len(intervals),
            "observed_claimed_seconds": covered_seconds(intervals) if intervals else None,
            "operator_reported_investigation_seconds": covered_seconds(investigation) if investigation else None}


def _median(values):
    known = [v for v in values if v is not None]
    return {"sample_count": len(known), "median": median(known) if known else None}


def history(conn, owner, tenant, days, now):
    start = now - days * 86400
    scope = owner, tenant or "", start, now
    # INTEGER-affinity columns may contain ISO strings on older boards.
    closed = conn.execute(
        "SELECT t.id,t.title,t.created_at,t.completed_at,c.estimate_minutes FROM tasks t "
        "JOIN task_commitments c ON c.task_id=t.id WHERE c.owner=? AND COALESCE(t.tenant,'')=? "
        "AND t.status IN ('done','archived') AND (t.completed_at BETWEEN ? AND ? OR typeof(t.completed_at)='text')",
        scope,
    )
    completed, groups = [], defaultdict(list)
    for row in closed:
        stamp = kb._to_epoch(row["completed_at"])
        if stamp is None or not start <= stamp <= now:
            continue
        title = " ".join((kb._lossy_text(row["title"]) or "").split())
        entry = {"id": row["id"], "title": title, "closed": stamp, "lead": _lead_time(row["created_at"], stamp),
                 "estimate": row["estimate_minutes"]}
        completed.append(entry)
        if title:
            groups[title.casefold()].append(entry)
    repeated = []
    for rows in groups.values():
        if len(rows) < 2:
            continue
        latest = max(rows, key=lambda r: (r["closed"], r["id"]))
        repeated.append({"title": kb.redact_review_value(latest["title"]), "completed_cards": len(rows),
                         "latest_task_id": latest["id"], "creation_to_completion_seconds": _median(r["lead"] for r in rows),
                         "planning_estimate_minutes": _median(r["estimate"] for r in rows)})
    repeated.sort(key=lambda r: (-r["completed_cards"], r["latest_task_id"]))
    events = conn.execute(
        "SELECT e.task_id,e.kind,e.created_at,CASE WHEN json_valid(e.payload) THEN json_extract(e.payload,'$.kind') END cause "
        "FROM task_events e JOIN task_commitments c ON c.task_id=e.task_id JOIN tasks t ON t.id=c.task_id "
        "WHERE c.owner=? AND COALESCE(t.tenant,'')=? AND (e.created_at BETWEEN ? AND ? OR typeof(e.created_at)='text') "
        "AND e.kind IN ('blocked','dependency_wait','block_loop_detected') "
        "AND CASE WHEN json_valid(e.payload) THEN COALESCE(json_extract(e.payload,'$.classified_in_place'),0)=0 ELSE 1 END",
        scope,
    )
    counts, affected, loops = Counter(), defaultdict(set), Counter()
    for event in events:
        stamp = kb._to_epoch(event["created_at"])
        if stamp is None or not start <= stamp <= now:
            continue
        cause = "dependency" if event["kind"] == "dependency_wait" else event["cause"]
        if cause not in ("needs_input", "capability", "transient", "dependency"):
            cause = "unspecified"
        counts[cause] += 1
        affected[cause].add(event["task_id"])
        loops[cause] += event["kind"] == "block_loop_detected"
    return {"days": days, "since": datetime.fromtimestamp(start, timezone.utc).isoformat(),
            "completed_cards": len(completed), "creation_to_completion_seconds": _median(r["lead"] for r in completed),
            "planning_estimate_minutes": _median(r["estimate"] for r in completed),
            "repeated_title_groups": len(repeated), "repeated_title_candidates": repeated[:20],
            "recorded_block_events": [{"cause": cause, "events": count, "distinct_cards": len(affected[cause]),
                                       "loop_escalations": loops[cause]} for cause, count in sorted(counts.items())]}
