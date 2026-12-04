"""Kanban decomposer — fan a triage task out into a graph of child tasks.

Invoked by ``hermes kanban decompose [task_id | --all]`` and the gateway
dispatcher's auto-decompose path. Reads the profile roster (with
descriptions), asks the auxiliary LLM for a task graph in JSON, then
atomically creates the children, links them under the root, and flips the
root ``triage -> todo``. The root stays alive as parent of every leaf child so
it wakes back up when the graph completes and its assignee (the orchestrator
profile) can judge completion and add more work.

Mirrors ``kanban_specify`` (lazy aux import, lenient parse, never raises on
expected failures). ``fanout=false`` collapses to the ``specify`` behaviour
(tighten + promote, no children), making ``decompose`` a strict superset.
Unknown assignees are rewritten to ``default_assignee`` — a child NEVER ends
up with ``assignee=None``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Optional

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_graph import DecompositionBudgetExceeded, decompose_triage_task
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import profiles as profiles_mod
from hermes_cli.kanban_specify import (
    _call_aux, _extract_json_blob, _load_triage_task, _task_prompt_fields, _title_body,
)
from hermes_cli.kanban_specify import _profile_author as _specify_author

logger = logging.getLogger(__name__)


_SYSTEM_PROMPT = """You are the Kanban decomposer for the Hermes Agent board.

A user dropped a rough idea into the Triage column. Your job is to break it
into a small graph of concrete child tasks and route each one to the best-
matching profile from the available roster.

You will be given:
  - The original task title and body
  - The list of available profiles (each with name + description)
  - The fallback "default_assignee" used when no profile fits

Output a single JSON object with this exact shape:

  {
    "fanout": true,
    "parallel_workers": <desired number of simultaneous workers, at least 1>,
    "rationale": "<one sentence on why this decomposition>",
    "tasks": [
      {
        "title": "<concrete task title, imperative voice, <= 80 chars>",
        "body":  "<detailed spec for the worker on this child task>",
        "assignee": "<profile name from the roster, or null for default>",
        "parents": [<int>, ...]
      },
      ...
    ]
  }

Rules:
  - "parents" is a list of INDICES (0-based) into this same "tasks" list,
    expressing actual data dependencies. Tasks with no parents run in
    PARALLEL. Tasks with parents wait until every parent completes.
  - Use independent children when their work can be verified separately.
    Consider the coordination cost, deadline and complexity before splitting.
    Use a single worker for a small task where a handoff would duplicate work.
    Set parallel_workers to 1 for serial work or expensive shared resources.
    Use additional workers only for independently executable units. Honor the
    supplied worker-card budget and parallel ceiling. A missing limit is unconfigured.
  - Use 2-6 tasks for normal work. Don't create 20 tiny tasks. Don't
    cram everything into 1 task.
  - Pick assignees from the roster by matching the task to the profile's
    DESCRIPTION (not just the name). When nothing matches well, use null
    and the system will route to the default_assignee.
  - Each child task body is what a fresh worker will read with no other
    context — be specific about goal, approach, and acceptance criteria.

When the task is genuinely a single unit of work (no useful decomposition),
return:

  {
    "fanout": false,
    "rationale": "<one sentence>",
    "title": "<tightened title>",
    "body":  "<concrete spec for a single worker>",
    "assignee": "<profile name from the roster, or null for default>"
  }

In that case the task stays as one work item, just with a tightened spec and
a concrete assignee. If no profile fits, use null and the system will route to
the default_assignee.

No preamble, no closing remarks, no code fences. Output only the JSON object.
"""


_USER_TEMPLATE = """Task id: {task_id}
Title: {title}
Body:
{body}

Available profiles (assignees you may pick from):
{roster}

Default assignee (used when no profile fits a task): {default_assignee}

Board planning inputs: {planning_inputs}
"""


_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


@dataclass
class DecomposeOutcome:
    """Result of decomposing a single triage task."""

    task_id: str
    ok: bool
    reason: str = ""
    fanout: bool = False
    child_ids: list[str] | None = None
    new_title: Optional[str] = None


def _profile_author() -> str:
    """Mirror of ``hermes_cli.kanban._profile_author``."""
    return _specify_author("decomposer")


def _resolve_profile_from_cfg(cfg: dict, key: str, *, fallback: Optional[str] = None) -> str:
    """``kanban.<key>`` if it names an existing profile, else ``fallback``
    (the root task's own assignee) if that does, else the active default
    profile — so a task is never stranded for lack of an owner.
    ``orchestrator_profile`` owns the root after fan-out; ``default_assignee``
    catches children the decomposer can't route.

    The root's assignee sits before the active profile because the decomposer
    runs inside whatever profile hosts the dispatcher — an operator's
    credential-less incognito profile, say — and that profile must never
    silently become the owner of work the card was assigned away from (#114294).
    """
    kanban_cfg = cfg.get("kanban", {}) if isinstance(cfg, dict) else {}
    explicit = (kanban_cfg.get(key) or "").strip()
    for candidate in (explicit, (fallback or "").strip()):
        if candidate:
            try:
                if profiles_mod.profile_exists(candidate):
                    return candidate
            except Exception:
                pass
    try:
        return profiles_mod.get_active_profile_name() or "default"
    except Exception:
        return "default"


def _build_roster() -> tuple[list[dict], set[str]]:
    """``(roster_for_prompt, valid_assignee_names)``; entries are
    ``{name, description, has_description}``."""
    try:
        all_profiles = profiles_mod.list_profiles()
    except Exception as exc:
        logger.warning("decompose: failed to list profiles: %s", exc)
        return [], set()
    roster = []
    for p in all_profiles:
        desc = (p.description or "").strip()
        roster.append({
            "name": p.name,
            "description": desc or f"(no description; profile named {p.name!r})",
            "has_description": bool(desc),
        })
    return roster, {p.name for p in all_profiles}


def _format_roster(roster: list[dict]) -> str:
    if not roster:
        return "  (no profiles installed — decomposer cannot route work)"
    return "\n".join(
        f"  - {entry['name']}{'' if entry['has_description'] else ' ⚠ undescribed'}: {entry['description']}"
        for entry in roster
    )


@dataclass
class _Routing:
    """Config-derived routing context for one decomposition."""

    orchestrator: str
    default_assignee: str
    auto_promote: bool
    roster: list[dict]
    valid_names: set[str]
    max_cards: int | None = None
    max_parallel: int | None = None
    host_cap: int | None = None


def _assignment(selected, routing, existing=None):
    if existing:
        return {"profile": existing, "basis": "existing_assignment"}
    if isinstance(selected, str) and selected.strip() in routing.valid_names:
        profile = selected.strip()
        described = any(p["name"] == profile and p["has_description"] for p in routing.roster)
        return {"profile": profile, "basis": "described_roster_profile" if described else "named_roster_profile"}
    return {"profile": routing.default_assignee, "basis": "default_unmatched" if selected else "default_requested"}


def _load_routing(*, root_assignee: Optional[str] = None) -> _Routing:
    from hermes_cli.config import load_config_readonly
    try:
        cfg = load_config_readonly()
    except Exception as exc:
        raise ValueError("Unable to read Kanban routing settings") from exc
    kanban_cfg = cfg.get("kanban", {}) if isinstance(cfg, dict) else {}
    for key in ("decomposition_max_cards", "decomposition_max_parallel"):
        limit = kanban_cfg.get(key)
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 2147483647):
            raise ValueError(f"kanban.{key} must be a positive integer or null")
    roster, valid_names = _build_roster()
    from hermes_cli.kanban_db_dispatch import resolve_max_in_progress
    configured = kanban_cfg.get("max_in_progress")
    host_cap = resolve_max_in_progress(configured if type(configured) is int and configured > 0 else None)
    return _Routing(
        orchestrator=_resolve_profile_from_cfg(cfg, "orchestrator_profile", fallback=root_assignee),
        default_assignee=_resolve_profile_from_cfg(cfg, "default_assignee", fallback=root_assignee),
        auto_promote=bool(kanban_cfg.get("auto_promote_children", True)),
        roster=roster,
        valid_names=valid_names,
        max_cards=kanban_cfg.get("decomposition_max_cards"), max_parallel=kanban_cfg.get("decomposition_max_parallel"),
        host_cap=host_cap,
    )


def _apply_single(task: kb.Task, parsed: dict, routing: _Routing, author: str, planning_inputs=None) -> DecomposeOutcome:
    """``fanout=false``: single-task spec promotion (same effect as specify)."""
    title_val, body_val = _title_body(parsed)
    assignment = _assignment(parsed.get("assignee"), routing, task.assignee)
    assignee_val = None if task.assignee else assignment["profile"]
    if title_val is None and body_val is None:
        return DecomposeOutcome(task.id, False, "decomposer returned fanout=false with no title/body")
    with kbc.connect_closing() as conn:
        ok = kb.specify_triage_task(
            conn, task.id, title=title_val, body=body_val, assignee=assignee_val, author=author,
            routing_decision={"mode": "single", "assignment": assignment, "planning_inputs": planning_inputs},
        )
    if not ok:
        return DecomposeOutcome(task.id, False, "task moved out of triage before promotion")
    return DecomposeOutcome(task.id, True, "single task (no fanout)", fanout=False, new_title=title_val)


def _clean_children(task_id: str, raw_tasks: list, routing: _Routing) -> tuple[list[dict], str]:
    """Validate/normalise the LLM's ``tasks`` list; ``(children, "")`` or ``([], reason)``.
    Unknown assignees route to the default; never assignee=None."""
    children: list[dict] = []
    for idx, entry in enumerate(raw_tasks):
        if not isinstance(entry, dict):
            return [], f"tasks[{idx}] is not an object"
        title = entry.get("title")
        if not isinstance(title, str) or not title.strip():
            return [], f"tasks[{idx}].title is missing or empty"
        body = entry.get("body")
        assignee = entry.get("assignee")
        assignment = _assignment(assignee, routing)
        if isinstance(assignee, str) and assignee.strip() and assignee.strip() not in routing.valid_names:
            logger.info(
                "decompose: task %s child %d picked unknown assignee %r — "
                "routing to default_assignee %r",
                task_id, idx, assignee, routing.default_assignee,
            )
        parents = entry.get("parents", [])
        if not isinstance(parents, list) or any(type(p) is not int or not 0 <= p < len(raw_tasks) or p == idx for p in parents):
            return [], f"tasks[{idx}] has an invalid dependency"
        children.append({
            "title": title.strip()[:200],
            "body": body.strip() if isinstance(body, str) else "",
            "assignee": assignment["profile"], "assignment": assignment,
            "parents": list(dict.fromkeys(parents)),
        })
    return children, ""


def _keep_original(task_id, routing, author):
    with kbc.connect_closing() as conn:
        ok = kb.specify_triage_task(conn, task_id, assignee=routing.default_assignee, author=author,
                                    routing_decision={"mode": "single", "basis": "worker_card_budget",
                                                      "assignment": {"profile": routing.default_assignee,
                                                                     "basis": "default_requested"}})
    return DecomposeOutcome(task_id, ok, "worker-card budget preserved the original task" if ok else "task left triage")


def _apply_fanout(task_id: str, parsed: dict, routing: _Routing, author: str, planning_inputs=None) -> DecomposeOutcome:
    raw_tasks = parsed.get("tasks") or []
    if not isinstance(raw_tasks, list) or not raw_tasks:
        return DecomposeOutcome(task_id, False, "decomposer returned fanout=true with empty tasks list")
    children, reason = _clean_children(task_id, raw_tasks, routing)
    if reason:
        return DecomposeOutcome(task_id, False, reason)
    requested = parsed.get("parallel_workers")
    if requested is not None and (type(requested) is not int or requested < 1):
        return DecomposeOutcome(task_id, False, "parallel_workers must be a positive integer")
    limit = routing.max_parallel
    if requested is not None:
        limit = min(len(children), requested, limit if limit is not None else requested)
    try:
        with kbc.connect_closing() as conn:
            child_ids = decompose_triage_task(
                conn,
                task_id,
                root_assignee=routing.orchestrator,
                children=children,
                author=author,
                auto_promote=routing.auto_promote,
                max_cards=routing.max_cards, max_parallel=limit, planning_inputs=planning_inputs,
            )
    except DecompositionBudgetExceeded:
        return _keep_original(task_id, routing, author)
    except ValueError as exc:
        return DecomposeOutcome(task_id, False, f"DB rejected graph: {exc}")
    except Exception as exc:
        logger.exception("decompose: DB error on task %s", task_id)
        return DecomposeOutcome(task_id, False, f"DB error: {type(exc).__name__}")
    if child_ids is None:
        return DecomposeOutcome(task_id, False, "task already decomposed or moved out of triage")
    return DecomposeOutcome(
        task_id, True, f"decomposed into {len(child_ids)} children", fanout=True, child_ids=child_ids,
    )


def decompose_task(
    task_id: str,
    *,
    author: Optional[str] = None,
    timeout: Optional[int] = None,
) -> DecomposeOutcome:
    """Decompose a triage task into a graph of child tasks. Expected failures
    (not in triage, no aux client, API error, malformed/empty reply) surface
    as ``ok=False``."""
    task, reason = _load_triage_task(task_id)
    if task is None:
        return DecomposeOutcome(task_id, False, reason)

    try:
        routing = _load_routing(root_assignee=task.assignee)
    except ValueError as exc:
        return DecomposeOutcome(task_id, False, str(exc))
    with kbc.connect_closing() as conn:
        commitment = conn.execute("SELECT due_at,estimate_minutes FROM task_commitments WHERE task_id=?",
                                  (task_id,)).fetchone()
        remaining = conn.execute(
            "SELECT MIN(l.max_cards-l.allocated) FROM task_decomposition_members m "
            "JOIN task_decomposition_limits l ON m.root_id=l.root_id WHERE m.task_id=?", (task_id,)).fetchone()[0]
        running = conn.execute("SELECT COUNT(*) FROM tasks WHERE status='running'").fetchone()[0]
    limits = [n for n in (remaining, routing.max_cards) if n is not None]
    audit_author = author or _profile_author()
    if remaining == 0:
        return _keep_original(task_id, routing, audit_author)
    planning_inputs = {"priority": task.priority, "due_unix_seconds": commitment[0] if commitment else None,
                       "estimate_minutes": commitment[1] if commitment else None,
                       "remaining_worker_cards": min(limits) if limits else None, "parallel_ceiling": routing.max_parallel,
                       "host_worker_cap": routing.host_cap, "running_on_this_board": running}
    raw, reason = _call_aux(
        "decompose", task_id, aux_task="kanban_decomposer", system=_SYSTEM_PROMPT,
        user=_USER_TEMPLATE.format(
            **_task_prompt_fields(task),
            roster=_format_roster(routing.roster),
            default_assignee=routing.default_assignee,
            planning_inputs=planning_inputs,
        ),
        max_tokens=4000, timeout=timeout or 180, log=logger,
    )
    if raw is None:
        return DecomposeOutcome(task_id, False, reason)

    parsed = _extract_json_blob(raw, _FENCE_RE)
    if parsed is None:
        return DecomposeOutcome(task_id, False, "LLM returned malformed JSON")

    if not parsed.get("fanout"):
        return _apply_single(task, parsed, routing, audit_author, planning_inputs)
    return _apply_fanout(task_id, parsed, routing, audit_author, planning_inputs)


def list_triage_ids(*, tenant: Optional[str] = None) -> list[str]:
    """Return task ids currently in the triage column."""
    with kbc.connect_closing() as conn:
        rows = kb.list_tasks(conn, status="triage", tenant=tenant, limit=1000)
    return [row.id for row in rows]
