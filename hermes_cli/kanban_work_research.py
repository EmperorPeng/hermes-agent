"""Prepare operator-selected public research topics for upcoming personal commitments."""

import asyncio
from contextlib import ExitStack
from datetime import datetime
import json
import os
import time
from uuid import uuid4

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _owner
from hermes_cli.kanban_operator_review import review_digest


def _text(value, limit):
    return (isinstance(value, str) and 0 < len(value) <= limit and value.strip() == value and value.isprintable()
            and kb.redact_review_value(value) == value)


def topics():
    from hermes_cli.config import load_config_readonly

    config = load_config_readonly().get("kanban") or {}
    configured = config.get("learn_research_topics", []) if isinstance(config, dict) else []
    active = {}
    for rule in configured if isinstance(configured, list) else ():
        if not isinstance(rule, dict) or set(rule) != {"profile", "board", "tenant", "label", "title_terms", "public_query", "days"}:
            continue
        terms = rule["title_terms"]
        if (rule["profile"] != _owner() or not _text(rule["board"], 64) or not _text(rule["label"], 120)
                or rule["tenant"] is not None and not _text(rule["tenant"], 128)
                or not isinstance(terms, list) or not 1 <= len(terms) <= 12 or not all(_text(t, 80) for t in terms)
                or not _text(rule["public_query"], 500) or type(rule["days"]) is not int or not 1 <= rule["days"] <= 90):
            continue
        try:
            board = kb._normalize_board_slug(rule["board"])
        except ValueError:
            continue
        if board != rule["board"]:
            continue
        active[review_digest(rule)] = rule
    return active


def _matches(rule, title, due, now):
    return (type(due) is int and now <= due <= now + rule["days"] * 86400
            and all(term.casefold() in title.casefold() for term in rule["title_terms"]))


def _candidate(conn, rule, now):
    rows = conn.execute(
        "SELECT t.id,t.title,c.due_at FROM task_commitments c JOIN tasks t ON t.id=c.task_id "
        "WHERE c.owner=? AND t.tenant IS ? AND t.status IN ('ready','todo','running','scheduled') "
        "AND (t.assignee IS NULL OR t.assignee=c.owner) AND c.due_at BETWEEN ? AND ? "
        "AND EXISTS(SELECT 1 FROM task_commitment_sources s WHERE s.task_id=t.id) ORDER BY c.due_at,t.id",
        (rule["profile"], rule["tenant"], now, now + rule["days"] * 86400),
    )
    return next((task for task, title, due in rows if _matches(rule, title, due, now)), None)


def _claim(conn, key, rule):
    now = int(time.time())
    with kb.write_txn(conn):
        task = _candidate(conn, rule, now)
        if not task:
            conn.execute("DELETE FROM work_research_briefs WHERE rule_id=?", (key,))
            return None
        lease = uuid4().hex
        claimed = conn.execute(
            "INSERT INTO work_research_briefs(rule_id,owner,tenant,task_id,state,lease,retry_at) "
            "VALUES(?,?,?,?,'checking',?,?) ON CONFLICT(rule_id) DO UPDATE SET task_id=excluded.task_id, "
            "state='checking',lease=excluded.lease,retry_at=excluded.retry_at WHERE work_research_briefs.retry_at<=?",
            (key, rule["profile"], rule["tenant"] or "", task, lease, now + 300, now),
        )
        return lease if claimed.rowcount else None


def _permitted(key, keep_running):
    from gateway.kanban_watchers_common import _kanban_dispatch_allowed
    return keep_running() and _kanban_dispatch_allowed() and key in topics()


def _fetch(key, rule, keep_running):
    from hermes_cli.kanban_learn import search
    from hermes_cli.kanban_learn_article import inspect_article

    hits = asyncio.run(asyncio.wait_for(search(rule["public_query"], 2), timeout=40))
    articles = []
    for hit in hits:
        if not _permitted(key, keep_running):
            break
        try:
            article = inspect_article(hit["url"], excerpt=True)
        except (ValueError, OSError, RecursionError):
            articles.append({"url": hit["url"], "title": hit["title"][:250], "state": "unavailable"})
            continue
        articles.append({"state": "available", "url": article["canonical_url"], "title": kb.redact_review_value(article["title"])[:250],
                         "revision": article["revision"], "updated_at": article["updated_at"],
                         "document_id": article["document_id"], "excerpt": article["excerpt"],
                         "selected_url": article["selected_url"], "content_sha256": article["content_sha256"]})
    return articles


def run_once(*, scope=None, keep_running=lambda: True):
    from hermes_cli.kanban_db_connect import connect_closing

    for key, rule in topics().items():
        board, tenant = rule["board"], rule["tenant"]
        if scope is not None and (board, tenant) != scope:
            continue
        if os.environ.get("HERMES_TENANT") and os.environ["HERMES_TENANT"] != tenant:
            continue
        if os.environ.get("HERMES_KANBAN_DB") and board != kb.get_current_board():
            continue
        if not kb.board_exists(board) or not kb.kanban_db_path(board).is_file() or not _permitted(key, keep_running):
            continue
        with kb.scoped_current_board(board), connect_closing(board=board) as conn:
            lease = _claim(conn, key, rule)
            if lease is None:
                continue
            try:
                if not _permitted(key, keep_running):
                    return {"state": "deferred"}
                articles = _fetch(key, rule, keep_running)
                state = ("prepared" if any(a["state"] == "available" for a in articles)
                         else "unavailable" if articles else "no_results")
            except (OSError, RuntimeError, ValueError, TimeoutError):
                state, articles = "unavailable", []
            now = int(time.time())
            allowed = _permitted(key, keep_running)
            with kb.write_txn(conn):
                task = _candidate(conn, rule, now) if allowed else None
                if not task:
                    conn.execute("DELETE FROM work_research_briefs WHERE rule_id=? AND lease=?", (key, lease))
                    return {"state": "deferred"}
                updated = conn.execute(
                    "UPDATE work_research_briefs SET state=?,lease=NULL,task_id=?,checked_at=?,retry_at=?, "
                    "articles=CASE WHEN ? THEN ? ELSE articles END, prepared_at=CASE WHEN ? THEN ? ELSE prepared_at END "
                    "WHERE rule_id=? AND lease=?", (state, task, now, now + (3600 if state == "unavailable" else 86400),
                    state != "unavailable", json.dumps(articles, ensure_ascii=False), state != "unavailable", now, key, lease),
                )
            return {"state": state if updated.rowcount else "superseded", "topic": rule["label"]}
    return {"state": "no_pending_research"}


def for_work(conn, tenant, items):
    if not items:
        return {}
    rules = {k: v for k, v in topics().items() if v["board"] == kb.get_current_board() and v["tenant"] == tenant}
    if not rules or not items:
        return {}
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_research_briefs'").fetchone()
    rows = {} if not exists else {row["rule_id"]: row for row in conn.execute(
        "SELECT * FROM work_research_briefs WHERE owner=? AND tenant=?", (_owner(), tenant or ""))}
    now, by_task = int(time.time()), {}
    for item in items:
        if (not item["has_source"] or item["status"] not in ("ready", "todo", "running", "scheduled")
                or "delegated" in item["flags"] or not item["due_at"]):
            continue
        due = item["due_at"]
        if isinstance(due, str):
            due = int(datetime.fromisoformat(due).timestamp())
        for key, rule in rules.items():
            if not _matches(rule, item["title"], due, now):
                continue
            row = rows.get(key)
            brief = {"topic_id": key, "label": rule["label"], "public_query": rule["public_query"], "state": "pending"}
            if row:
                brief.update(state=row["state"], checked_at=row["checked_at"], prepared_at=row["prepared_at"],
                             refresh_due=row["retry_at"] <= now)
                if row["articles"]:
                    articles = json.loads(row["articles"])
                    brief.update(articles=articles, revision=review_digest([key, articles]))
            by_task.setdefault(item["id"], []).append(brief)
    return by_task


def prune(conn):
    """Remove inactive or revoked topics when the operator sweeps this board."""
    active = topics()
    now = int(time.time())
    with kb.write_txn(conn):
        rows = conn.execute("SELECT rule_id FROM work_research_briefs WHERE owner=?", (_owner(),)).fetchall()
        removed = 0
        for (key,) in rows:
            rule = active.get(key)
            if not rule or rule["board"] != kb.get_current_board() or not _candidate(conn, rule, now):
                removed += conn.execute("DELETE FROM work_research_briefs WHERE rule_id=?", (key,)).rowcount
    return removed


def research_source_reader(conn, status):
    """Use only articles read from the selected, hash-matched board snapshot."""
    from functools import lru_cache
    from hermes_cli.kanban_document_review import _attachment_version, _task_directory
    from hermes_cli.kanban_learn import article_url
    from hermes_cli.kanban_learn_review import _observation, _read

    task = (status.get("plan") or status)["task_id"]
    directory = _task_directory(conn, task)
    sources = {}
    for entry in status["files"]:
        expected = entry["expected"]
        if entry["role"] != "source" or (expected.get("origin") or {}).get("provider") != "work-research":
            continue
        aid = expected["attachment_id"]
        try:
            current, size, data = _attachment_version(conn, directory, aid, output=False)
            if current == expected and size == len(data):
                records = json.loads(data)["articles"]
                if isinstance(records, list) and 1 <= len(records) <= 2 and all(isinstance(a, dict) for a in records):
                    sources[aid] = records
        except (ValueError, OSError, KeyError, TypeError, RuntimeError):
            continue
    read = lru_cache(maxsize=32)(_read)

    def compare(version):
        observations = []
        for pin in sources.get(version["attachment_id"], []):
            try:
                url = article_url(pin["url"])
                if "content_sha256" in pin and "selected_url" in pin:
                    result = _observation({**pin, "canonical_url": url}, read)
                    observations.append({"url": url, **result})
                else:
                    # The original format pinned identity and revision at the canonical URL.
                    result = read(url)
                    article = result.get("article", {})
                    state = ("unchanged" if article.get("revision") == pin["revision"]
                             and article.get("document_id") == pin["document_id"] else "needs_recheck")
                    observations.append({"url": url, "state": state})
            except (KeyError, ValueError, TypeError):
                observations.append({"state": "unavailable"})
        states = {o["state"] for o in observations}
        overall = ("changed" if states & {"updated", "moved", "redirected", "different_document", "address_gone"}
                   else "match" if states == {"unchanged"} else "unavailable")
        return {"status": overall, "articles": observations}
    return compare


def attach(conn, work_id, plan_id, topic_id, revision, tenant):
    from hermes_cli.kanban_commitments import detail
    from hermes_cli.kanban_document_sources import require_open_plan, store_source_snapshot

    with ExitStack() as cleanup, kb.write_txn(conn):
        work = detail(conn, work_id, tenant)
        task = kb.get_task(conn, work_id)
        require_open_plan(conn, plan_id)
        plan = kb.get_task(conn, plan_id)
        if plan.tenant != task.tenant or not conn.execute(
                "SELECT 1 FROM task_events WHERE task_id=? AND kind='work_document_draft_prepared' "
                "AND json_extract(payload,'$.task_id')=?", (plan_id, work_id)).fetchone():
            raise ValueError("Select the open document plan prepared from this personal work")
        item = {**work, "id": work_id, "has_source": bool(work["sources"]),
                "flags": ["delegated"] if task.assignee and task.assignee != work["owner"] else []}
        candidates = for_work(conn, tenant, [item]).get(work_id, [])
        brief = next((b for b in candidates if b["topic_id"] == topic_id and b.get("revision") == revision), None)
        if not brief or brief["state"] != "prepared" or brief["refresh_due"]:
            raise ValueError("Select the current prepared topic and revision from work-brief")
        evidence = {"label": brief["label"], "public_query": brief["public_query"],
                    "articles": [a for a in brief["articles"] if a["state"] == "available"]}
        data = json.dumps(evidence, ensure_ascii=False, indent=2).encode("utf-8")
        origin = {"provider": "work-research", "uri": f"kanban:research/{work_id}/{topic_id}/{revision}",
                  "topic_id": topic_id, "revision": revision}
        return store_source_snapshot(conn, plan_id, "official-research.json", data, "application/json", origin,
                                     work["owner"], cleanup=cleanup)
