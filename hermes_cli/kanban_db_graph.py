"""Task graph initialization and atomic decomposition persistence."""
from __future__ import annotations

import sqlite3
import time
import json
from typing import Any, Optional

def inherit_creator_origin(
    conn: sqlite3.Connection, task_id: str, creator_task_id: Optional[str], *,
    created_at: int, reserve_limits: bool = True,
) -> None:
    """Copy durable origin inside creation's transaction, never adding dependencies."""
    if not creator_task_id:
        return
    from hermes_cli.kanban_db import _inherit_notify_subs
    if reserve_limits:
        groups = _reserve_children(conn, creator_task_id, 1, None, None)
        conn.executemany("INSERT INTO task_decomposition_members(task_id,root_id) VALUES(?,?)",
                         ((task_id, root) for root in groups))

    conn.execute(
        "UPDATE tasks SET session_id = COALESCE(session_id, "
        "(SELECT session_id FROM tasks WHERE id = ?)) WHERE id = ?",
        (creator_task_id, task_id),
    )
    _inherit_notify_subs(conn, task_id, (creator_task_id,), created_at=created_at)


def initial_task_state(
    conn: sqlite3.Connection, parents: tuple[str, ...], initial_status: str,
    triage: bool, tenant: Optional[str],
) -> tuple[str, Optional[str]]:
    """Resolve state and tenant under the creator's write transaction.

    Parent order breaks ties in this soft namespace; explicit tenant wins.
    Validate parents even for parked tasks so links never dangle.
    """
    rows = {}
    if parents:
        rows = {row["id"]: row for row in conn.execute(
            "SELECT id, status, tenant FROM tasks WHERE id IN "
            "(" + ",".join("?" * len(parents)) + ")", parents,
        )}
        missing = [pid for pid in parents if pid not in rows]
        if missing:
            raise ValueError(f"unknown parent task(s): {', '.join(missing)}")
        if tenant is None:
            tenant = next((rows[pid]["tenant"] for pid in parents if rows[pid]["tenant"]), None)
    if initial_status == "blocked":
        return "blocked", tenant
    if triage:
        return "triage", tenant
    if any(row["status"] != "done" for row in rows.values()):
        return "todo", tenant
    return "ready", tenant


def _validate_children_graph(children: list) -> bool:
    """DB-free shape check + Kahn's cycle check on the sibling graph (a cycle
    would deadlock every involved child in ``todo`` forever)."""
    for idx, child in enumerate(children):
        if not isinstance(child, dict):
            raise ValueError(f"child[{idx}] is not a dict")
        title = child.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f"child[{idx}].title is required")
        parents_idx = child.get("parents") or []
        if not isinstance(parents_idx, list):
            raise ValueError(f"child[{idx}].parents must be a list")
        for p in parents_idx:
            if not isinstance(p, int) or p < 0 or p >= len(children):
                raise ValueError(f"child[{idx}].parents[{p}] is not a valid index into children")
            if p == idx:
                raise ValueError(f"child[{idx}] cannot list itself as a parent")

    in_deg = [0] * len(children)
    adj: list[list[int]] = [[] for _ in children]
    for i, c in enumerate(children):
        for p in (c.get("parents") or []):
            adj[p].append(i)
            in_deg[i] += 1
    queue = [i for i in range(len(children)) if in_deg[i] == 0]
    seen = 0
    independent_work = False
    while queue:
        independent_work |= len(queue) > 1
        seen += 1
        for nb in adj[queue.pop()]:
            in_deg[nb] -= 1
            if in_deg[nb] == 0:
                queue.append(nb)
    if seen != len(children):
        raise ValueError("cyclic dependency detected in decomposed children list")
    return independent_work


class DecompositionBudgetExceeded(ValueError):
    pass


def configured_limits(settings):
    limits = []
    for key in ("decomposition_max_cards", "decomposition_max_parallel"):
        limit = settings.get(key)
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 2147483647):
            raise ValueError(f"kanban.{key} must be a positive integer or null")
        limits.append(limit)
    return tuple(limits)


def saturated_groups(conn, task_id, additional=None):
    """Groups with no slot for this claim, including simulated claims in a dry-run tick."""
    rows = conn.execute(
        "SELECT l.root_id,l.max_parallel,(SELECT COUNT(*) FROM task_decomposition_members m "
        "JOIN tasks t ON t.id=m.task_id WHERE m.root_id=l.root_id AND t.status='running') AS used "
        "FROM task_decomposition_members own JOIN task_decomposition_limits l ON l.root_id=own.root_id "
        "WHERE own.task_id=? AND l.max_parallel IS NOT NULL", (task_id,))
    return [root for root, limit, used in rows if used + (additional or {}).get(root, 0) >= limit]


def _reserve_children(conn, task_id, count, max_cards, max_parallel):
    for limit in (max_cards, max_parallel):
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError("Decomposition limits must be positive integers")
    if max_cards is not None and count > max_cards:
        raise DecompositionBudgetExceeded("The proposed graph exceeds the configured worker-card budget")
    parents = conn.execute(
        "SELECT l.root_id,l.max_cards,l.allocated FROM task_decomposition_limits l JOIN task_decomposition_members m "
        "ON m.root_id=l.root_id WHERE m.task_id=?", (task_id,)).fetchall()
    if any(limit is not None and used + count > limit for _, limit, used in parents):
        raise DecompositionBudgetExceeded("The proposed graph exceeds its ancestor's remaining worker-card budget")
    groups = [root for root, _, _ in parents]
    conn.executemany("UPDATE task_decomposition_limits SET allocated=allocated+? WHERE root_id=?",
                     ((count, root) for root in groups))
    if max_cards is not None or max_parallel is not None:
        conn.execute("INSERT INTO task_decomposition_limits(root_id,max_parallel,max_cards,allocated) VALUES(?,?,?,?)",
                     (task_id, max_parallel, max_cards, count))
        conn.execute("INSERT INTO task_decomposition_members(task_id,root_id) VALUES(?,?)", (task_id, task_id))
        groups.append(task_id)
    return groups


def decompose_triage_task(
    conn: sqlite3.Connection, task_id: str, *, root_assignee: Optional[str], children: list[dict],
    author: Optional[str] = None, auto_promote: bool = True,
    max_cards: Optional[int] = None, max_parallel: Optional[int] = None,
    planning_inputs: Optional[dict] = None,
) -> Optional[list[str]]:
    """Fan a triage task out into children and move the root to ``todo``; the root
    waits on every child and wakes (``ready``) when all are done.

    ``children``: dicts of ``title`` (required), ``body``, ``assignee``,
    ``parents`` (indices into this list), optional workspace overrides.
    Returns child ids in input order, or None when the root is missing / not
    in triage, or has already decomposed. Atomic: malformed entries abort fan-out.
    """
    from hermes_cli.kanban_db import (
        _canonical_assignee, _link, _append_event, _insert_comment,
        write_txn, recompute_ready,
    )

    if not children:
        return None
    if root_assignee is not None:
        root_assignee = _canonical_assignee(root_assignee)
    independent_work = _validate_children_graph(children)

    # ONE txn so the fan-out is atomic; helpers that open their own write_txn
    # (create_task, link_tasks, add_comment) must not be called in here.
    now = int(time.time())
    with write_txn(conn):
        root_row = conn.execute(
            "SELECT id, status, tenant, priority, workspace_kind, workspace_path "
            "FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
        if root_row is None or root_row["status"] != "triage":
            return None
        # Dependency links alone do not imply lineage. The completion event is
        # committed with the graph, and survives re-triage or unlinking.
        if conn.execute(
            "SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'decomposed' LIMIT 1",
            (task_id,),
        ).fetchone() or conn.execute("SELECT 1 FROM task_decomposition_limits WHERE root_id=?", (task_id,)).fetchone():
            return None
        groups = _reserve_children(conn, task_id, len(children), max_cards, max_parallel)
        child_ids = [
            _insert_decomposed_child(conn, task_id, root_row, child, author, now)
            for child in children
        ]
        conn.executemany("INSERT INTO task_decomposition_members(task_id,root_id) VALUES(?,?)",
                         ((child_id, root) for child_id in child_ids for root in groups))
        # Sibling edges within the decomposed graph.
        for idx, child in enumerate(children):
            for p_idx in child.get("parents") or []:
                parent_id, child_id = child_ids[p_idx], child_ids[idx]
                _link(conn, parent_id, child_id)
                _append_event(conn, child_id, "linked", {"parent": parent_id, "child": child_id})
        # Root waits for the whole graph: link it under EVERY child (simpler
        # than computing leaves; cycle-free since the root is only ever a child).
        for cid in child_ids:
            _link(conn, cid, task_id)
        # Flip the root triage -> todo, assignee -> orchestrator.
        sets = ["status = 'todo'"]
        params: list[Any] = []
        if root_assignee is not None:
            sets.append("assignee = ?")
            params.append(root_assignee)
        params.append(task_id)
        conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?", tuple(params))
        if author and author.strip():
            _insert_comment(
                conn, task_id, author.strip(),
                "Decomposed into " + ", ".join(child_ids)
                + ". Root will wake when all children complete.",
                now,
            )
        _append_event(
            conn, task_id, "decomposed", {"child_ids": child_ids, "root_assignee": root_assignee,
                                         "mode": "parallel_eligible" if independent_work and max_parallel != 1 else "sequential",
                                         **({"planning_inputs": planning_inputs} if planning_inputs else {}),
                                         "max_parallel": max_parallel, "max_worker_cards": max_cards,
                                         "dependencies": {child_ids[i]: [child_ids[p] for p in child.get("parents", [])]
                                                          for i, child in enumerate(children)}},
        )
    # Outside the txn (own IMMEDIATE txn). ``auto_promote=False`` leaves the
    # children in ``todo`` for manual-review-first workflows.
    if auto_promote:
        recompute_ready(conn)
    return child_ids


def _insert_decomposed_child(
    conn: sqlite3.Connection, root_id: str, root_row: sqlite3.Row, child: dict,
    author: Optional[str], now: int,
) -> str:
    """Insert one decomposed child as ``todo`` (linked under the root later so
    the dispatcher only ever sees a coherent graph); returns its id.

    Workspace: per-child override wins, else inherit the root's kind. Path
    inherits only when kinds match (a 'dir' child must not point at the
    root's worktree) and NEVER for worktrees — siblings dispatch concurrently
    and one shared checkout would put them all on the first sibling's branch
    with no lock; leaving it unset makes dispatch materialize a fresh
    ``<repo>/.worktrees/<child-id>`` per child from the board anchor.
    """
    from hermes_cli.kanban_db import (
        _new_task_id, _canonical_assignee, _append_event,
    )

    root_ws_kind = root_row["workspace_kind"] or "scratch"
    child_ws_kind = child.get("workspace_kind") or root_ws_kind
    if child.get("workspace_path"):
        child_ws_path = child.get("workspace_path")
    elif child_ws_kind == "worktree":
        child_ws_path = None
    elif child_ws_kind == root_ws_kind:
        child_ws_path = root_row["workspace_path"]
    else:
        child_ws_path = None
    new_id = _new_task_id()
    body = child.get("body")
    conn.execute(
        "INSERT INTO tasks "
        "(id, title, body, assignee, status, workspace_kind, "
        " workspace_path, tenant, priority, created_at, created_by) "
        "VALUES (?, ?, ?, ?, 'todo', ?, ?, ?, ?, ?, ?)",
        (
            new_id, child["title"].strip(), body if isinstance(body, str) else None,
            _canonical_assignee(child.get("assignee")), child_ws_kind, child_ws_path,
            root_row["tenant"], root_row["priority"], now, (author or "decomposer"),
        ),
    )
    _append_event(
        conn, new_id, "created", {"by": author or "decomposer", "from_decompose_of": root_id,
                                 **({"assignment": child["assignment"]} if "assignment" in child else {})},
    )
    inherit_creator_origin(conn, new_id, root_id, created_at=now, reserve_limits=False)
    return new_id


def routing_status(conn, task_id, tenant):
    task = conn.execute("SELECT status,assignee,current_run_id FROM tasks WHERE id=? AND tenant IS ?",
                        (task_id, tenant)).fetchone()
    if not task:
        raise ValueError("Choose a task on this board in the current tenant")
    result = {"task_id": task_id, "status": task["status"], "assignee": task["assignee"],
              "current_run_id": task["current_run_id"], "limits": []}
    for row in conn.execute(
        "SELECT kind,payload,id FROM task_events WHERE task_id=? AND kind IN ('decomposed','swarm_routed','specified','created') "
        "AND json_valid(payload) ORDER BY id", (task_id,)
    ):
        data = json.loads(row["payload"])
        if not isinstance(data, dict):
            continue
        if row["kind"] == "created" and data.get("assignment"):
            result["original_assignment"] = data["assignment"]
        if row["kind"] == "specified" and data.get("routing_decision"):
            result["decision"] = {**data["routing_decision"], "event_id": row["id"]}
        if row["kind"] in ("decomposed", "swarm_routed"):
            result["decision"] = {"event_id": row["id"], "mode": data.get("mode", "graph"),
                                  "worker_cards": len(data["child_ids"]), "inputs": data.get("planning_inputs")}
            children = conn.execute(
                "SELECT t.id,t.status,t.assignee,t.current_run_id,"
                "(SELECT json_extract(payload,'$.assignment.basis') FROM task_events "
                "WHERE task_id=t.id AND kind='created' AND json_valid(payload) ORDER BY id LIMIT 1) AS assignment_basis "
                "FROM json_each(?) child JOIN tasks t ON t.id=child.value WHERE t.tenant IS ? ORDER BY child.key",
                (json.dumps(data["child_ids"]), tenant))
            result["children"] = [dict(child) for child in children]
            visible = {child["id"] for child in result["children"]}
            if "dependencies" in data:
                for child in result["children"]:
                    child["planned_parents"] = [p for p in data["dependencies"].get(child["id"], []) if p in visible]
                    if role := data.get("roles", {}).get(child["id"]):
                        child["role"] = role
                        child["assignment_basis"] = "explicit_swarm_assignment"
    for row in conn.execute(
        "SELECT l.root_id,l.max_cards,l.allocated,l.max_parallel,(SELECT count(*) FROM task_decomposition_members m "
        "JOIN tasks t ON t.id=m.task_id WHERE m.root_id=l.root_id AND t.status='running') AS running "
        "FROM task_decomposition_limits l WHERE l.root_id=? OR l.root_id IN "
        "(SELECT root_id FROM task_decomposition_members WHERE task_id=?) ORDER BY l.root_id", (task_id, task_id)
    ):
        result["limits"].append(dict(row))
    return result
