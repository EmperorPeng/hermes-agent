"""``hermes kanban …`` — dispatch (``kanban_command``), task-verb handlers, ``run_slash`` for ``/kanban``.
DB work lives in ``kanban_db``; siblings: ``kanban_parser`` (argparse, re-exported ``build_parser``),
``kanban_output`` (text/--json), ``kanban_boards`` (``boards …``), ``kanban_ops`` (dispatch/daemon/
tail/watch/gc/repair).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import sys
import time
from pathlib import Path
from typing import Optional

from agent.adele_model_policy import ModelRouteDenied, local_model_scope
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_db_notify as kbn
from hermes_cli import kanban_swarm as ks
from hermes_cli import kanban_workflow
from hermes_cli.kanban_document_review import document_board_snapshot as _document_board_snapshot
from hermes_cli.kanban_output import (
    _ATTACHMENT_FIELDS, _RUNS_RUN_FIELDS, _SHOW_RUN_FIELDS, _bulk_apply, _err,
    _fmt_counts, _fmt_task_line, _fmt_ts, _json_out, _obj_dict, _print_json,
    _task_to_dict,
)
from hermes_cli.kanban_boards import _dispatch_boards
from hermes_cli.kanban_ops import (
    _cmd_daemon, _kanban_config, _cmd_dispatch, _cmd_gc, _cmd_repair, _cmd_tail, _cmd_watch,
)
from hermes_cli.kanban_parser import build_parser


# --- Flag parsing helpers ---

def _none_profile(value: str) -> Optional[str]:
    """``none`` / ``-`` / ``null`` mean "unassign"."""
    return None if value.lower() in {"none", "-", "null"} else value


def _parse_metadata_flag(raw: Optional[str]) -> tuple[Optional[dict], int]:
    """Parse ``--metadata`` JSON; returns ``(dict|None, rc)`` with rc=2 on error."""
    if not raw:
        return None, 0
    try:
        metadata = json.loads(raw)
        if not isinstance(metadata, dict):
            raise ValueError("must be a JSON object")
    except (ValueError, json.JSONDecodeError) as exc:
        return None, _err(f"kanban: --metadata: {exc}", 2)
    return metadata, 0


def _run_state_kwargs(args: argparse.Namespace, cmd: str) -> tuple[Optional[dict[str, str]], int]:
    """``--state-type``/``--state-name`` must be given together: ``(kwargs, 0)`` or ``(None, 2)``."""
    st = getattr(args, "state_type", None)
    sn = getattr(args, "state_name", None)
    if (st is None) != (sn is None):
        return None, _err(f"kanban {cmd}: pass both --state-type and --state-name, or omit both", 2)
    return ({} if st is None else {"state_type": st, "state_name": sn}), 0


def _parse_workspace_flag(value: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """``--workspace`` -> ``(kind, path|None)``: ``scratch``, ``worktree``, ``worktree:<p>``, ``dir:<p>``.
    Omitted -> ``(None, None)`` so ``create_task`` can tell "default" from an explicit scratch."""
    if not value:
        return (None, None)
    v = value.strip()
    if v in {"scratch", "worktree"}:
        return (v, None)
    for prefix, kind in (("dir:", "dir"), ("worktree:", "worktree")):
        if not v.startswith(prefix):
            continue
        path = v[len(prefix):].strip()
        if not path:
            raise argparse.ArgumentTypeError(f"--workspace {prefix} requires a path after the colon")
        return (kind, os.path.expanduser(path))
    raise argparse.ArgumentTypeError(f"unknown --workspace value {value!r}: use scratch, worktree, "
                                     "worktree:<path>, or dir:<path>")


def _parse_branch_flag(value: Optional[str]) -> Optional[str]:
    """Normalize an optional branch name from ``kanban create --branch``."""
    if value is None:
        return None
    branch = value.strip()
    if not branch:
        raise argparse.ArgumentTypeError("--branch requires a non-empty name")
    if branch.startswith("-"):
        raise argparse.ArgumentTypeError("--branch must not start with '-'")
    if any(ch.isspace() for ch in branch):
        raise argparse.ArgumentTypeError("--branch must not contain whitespace")
    return branch


def _check_dispatcher_presence(hermes_home: Optional[Path] = None) -> tuple[bool, str]:
    """``(running, message)`` for the "will anything dispatch this?" warning: True when a gateway is
    alive for this HERMES_HOME with ``kanban.dispatch_in_gateway`` on, else False + human guidance.
    Fails OPEN (probe/config errors -> ``(True, "")``) — a missed warning beats crying wolf.
    ``hermes_home`` scopes the probe to a profile dir (dashboard backend); CLI callers pass None.

    The dashboard plugin API passes it because the dashboard backend process can be running under a
    different HERMES_HOME than the profile the request targets, which otherwise produced a "no gateway is
    running" warning against a perfectly healthy profile gateway (#71211). CLI callers leave it ``None`` and
    keep the existing process-level behavior.
    """
    try:
        from gateway.status import resolve_gateway_liveness  # type: ignore

        # Same ladder as the dashboard status endpoints so PID-file-less / cross-container gateways
        # aren't misreported; use_cache=False because this one-shot probe must see the state now.
        liveness = resolve_gateway_liveness(profile_dir=hermes_home, use_cache=False)
    except Exception:
        return (True, "")  # can't probe — silent
    if liveness.probe_error:  # resolver swallows per-rung failures; "can't tell" != "no gateway"
        return (True, "")
    pid = liveness.pid
    # Even if the gateway is up, dispatch_in_gateway may be off (can't tell -> assume default).
    if pid and bool(_kanban_config().get("dispatch_in_gateway", True)):
        return (True, f"gateway pid={pid}, dispatch enabled")
    if pid:
        return (False, "Gateway is running but kanban.dispatch_in_gateway=false in "
                "config.yaml — the task will sit in 'ready' until you flip it "
                "back on and restart the gateway, OR run the legacy "
                "standalone daemon (`hermes kanban daemon --force`).")
    return (False, "No gateway is running — the task will sit in 'ready' until you "
            "start it. Run:\n    hermes gateway start\n"
            "The gateway hosts an embedded dispatcher (tick interval 60s by "
            "default); your task will be picked up on the next tick after "
            "the gateway comes up.")


# --- Command dispatch ---

def kanban_command(args: argparse.Namespace) -> int:
    """Entry point from ``hermes kanban …``; returns a shell-style exit code."""
    action = getattr(args, "kanban_action", None)
    if not action:
        parser = getattr(args, "_kanban_parser", None)
        if parser is not None:
            parser.print_help()
        else:
            print("usage: hermes kanban <action> [options]\n"
                  "Run 'hermes kanban --help' for the full list of actions.", file=sys.stderr)
        return 0

    # Fast-fail for UX only; the durable trust boundary is in kanban_db, since children can
    # import DB mutators directly.
    if _is_delegated_child_cli_mutation(args):
        return _err("kanban: delegate_task child contexts cannot mutate Kanban tasks via the CLI")

    # `boards …` manages board metadata and the current-board pointer itself, so it must ignore
    # the `--board` routing override (else `--board beta boards show` reports beta).
    if action == "boards":
        return _dispatch_boards(args)

    # `--board <slug>` pins HERMES_KANBAN_BOARD for the duration of this call so it inherits the
    # exact resolution the dispatcher uses for workers.
    board_override = getattr(args, "board", None)
    board_scope = contextlib.nullcontext()
    if board_override:
        try:
            normed = kb._normalize_board_slug(board_override)
        except ValueError as exc:
            return _err(f"kanban: {exc}", 2)
        if not normed:
            return _err("kanban: --board requires a slug", 2)
        # Boards other than 'default' must already exist — typoed slugs would otherwise silently
        # create an empty board.
        if normed != kb.DEFAULT_BOARD and not kb.board_exists(normed):
            return _err(f"kanban: board {normed!r} does not exist. "
                        f"Create it with `hermes kanban boards create {normed}`.")
        board_scope = kb.scoped_current_board(normed)

    with board_scope:
        # `repair` dispatches BEFORE auto-init: on a corrupt DB init_db() itself raises
        # KanbanDbCorruptError, which would turn every repair into "could not initialize database".
        if action == "repair":
            return _cmd_repair(args)
        # init_db is idempotent (one sqlite_master SELECT when tables exist) and prevents
        # "no such table: tasks" on first use from a fresh HERMES_HOME.
        try:
            kb.init_db()
        except Exception as exc:
            return _err(f"kanban: could not initialize database: {exc}")

        handler = _HANDLERS.get(action)
        if not handler:
            return _err(f"kanban: unknown action {action!r}", 2)
        try:
            return int(handler(args) or 0)
        except (ValueError, RuntimeError, PermissionError) as exc:
            return _err(f"kanban: {exc}")


# --- Handlers ---

def _profile_author() -> str:
    """Best-effort author name for an interactive CLI call."""
    from hermes_cli.profiles import current_profile_name
    return current_profile_name("user") or "user"


_DELEGATED_CHILD_DENIED_ACTIONS: frozenset[str] = frozenset({
    "init", "create", "swarm", "assign", "reclaim", "reassign", "link", "unlink",
    "claim", "comment", "attach", "attach-rm", "complete", "edit", "block",
    "schedule", "unblock", "promote", "archive", "dispatch", "daemon", "repair",
    "heartbeat", "notify-subscribe", "notify-unsubscribe", "specify", "decompose",
    "request-review", "request-changes", "reopen-review", "start-document", "save-document", "record-document-draft",
    "import-document-source", "import-test-evidence", "link-document-copy", "search-project-passages", "prepare-project-search",
    "cite-project-passage",
    "import-drive-source", "import-outlook-source", "track-work", "track-todo", "track-planner", "update-work", "correct-work-source", "support-log", "prepare-work-document",
    "ask-support-information", "mark-support-question-delivered", "receive-support-information", "resume-support-information",
    "review-support-hypothesis",
    "support-estimate", "support-sync-replies", "support-crm-deliver", "import-teams-transcript",
    "support-crm-review", "correct-support-crm",
    "apply-work-source", "inspect-project-pr", "record-project-entry", "project-history", "link-work-project-entry",
    "review-personal-mail", "personal-mail-drafts",
    "review-support-inquiry",
    "find-learn-docs", "attach-learn-evidence", "review-learn-evidence", "refresh-work-research", "attach-work-research",
    "service-health-issues", "attach-service-health", "check-service-health",
    "inspect-outlook-work", "track-outlook-work", "review-outlook-work", "review-teams-work",
    "find-meeting-times", "meeting-candidates",
    "work-presence", "work-feedback", "work-attention", "work-attention-report", "work-attention-calendar", "gc",
    "work-plan-preferences",
})

_DELEGATED_CHILD_DENIED_BOARD_ACTIONS: frozenset[str] = frozenset({
    "create", "new", "rm", "remove", "delete", "switch", "use", "rename",
    "set-default-workdir", "import",
})


def _is_delegated_child_cli_mutation(args: argparse.Namespace) -> bool:
    action = getattr(args, "kanban_action", None)
    if action == "boards":
        if (getattr(args, "boards_action", None) or "list") not in _DELEGATED_CHILD_DENIED_BOARD_ACTIONS:
            return False
    elif action not in _DELEGATED_CHILD_DENIED_ACTIONS:
        return False
    from agent.delegation_context import kanban_path_is_fenced

    return kanban_path_is_fenced(kb.kanban_home()) or kanban_path_is_fenced(kb.kanban_db_path())


def _joined_words(words) -> Optional[str]:
    """Free-text positional ``nargs="*"`` words -> stripped string, or None when absent."""
    return " ".join(words).strip() if words else None


def _stripped_or_none(value: Optional[str]) -> Optional[str]:
    """``None`` stays ``None``; otherwise strip, and treat the empty string as ``None``."""
    return None if value is None else (value.strip() or None)


def _ok_or_err(ok, fail: str, done: str) -> int:
    """Single-mutation handlers: print ``done`` (rc 0) or ``fail`` to stderr (rc 1)."""
    if not ok:
        return _err(fail)
    print(done)
    return 0


def _bulk_ids(args: argparse.Namespace) -> list[str]:
    """Positional ``task_id`` plus ``--ids`` extras (bulk verbs)."""
    return [args.task_id] + list(getattr(args, "ids", None) or [])


def _require_ids(args: argparse.Namespace) -> tuple[list[str], int]:
    """``args.task_ids`` -> ``(ids, 0)`` or ``([], 1)`` after printing the standard error."""
    ids = list(args.task_ids or [])
    if not ids:
        return ids, _err("at least one task_id is required")
    return ids, 0


def _parse_duration(val) -> Optional[int]:
    """``30s`` / ``5m`` / ``2h`` / ``1d`` or a raw integer → seconds; None for empty input;
    ValueError on malformed input."""
    if val is None or val == "":
        return None
    s = str(val).strip().lower()
    try:
        return int(s)  # bare integer → seconds
    except ValueError:
        pass
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if not (s and s[-1] in units):
        raise ValueError(f"malformed duration {val!r} (expected 30s, 5m, 2h, 1d, or a number)")
    try:
        n = float(s[:-1])
    except ValueError as exc:
        raise ValueError(f"malformed duration {val!r}") from exc
    return int(n * units[s[-1]])


def _cmd_init(args: argparse.Namespace) -> int:
    path = kb.init_db()
    print(f"Kanban DB initialized at {path}")
    print()
    # Profiles on disk == assignees already addressable.
    try:
        profiles = kb.list_profiles_on_disk()
    except Exception:
        profiles = []
    if profiles:
        print(f"Discovered {len(profiles)} profile(s) on disk; any of these can be an --assignee:")
        for name in profiles:
            print(f"  {name}")
    else:
        print("No profiles found under ~/.hermes/profiles/.\n"
              "Create one with `hermes -p <name> setup` before assigning tasks.")
    print(
        "\nNext step: start the gateway so ready tasks actually get picked up.\n"
        "  hermes gateway start\n\n"
        "The gateway hosts an embedded dispatcher that ticks every 60 seconds\n"
        "by default (config: kanban.dispatch_interval_seconds). Without a\n"
        "running gateway, tasks stay in 'ready' forever."
    )
    return 0


def _cmd_heartbeat(args: argparse.Namespace) -> int:
    with kbc.connect_closing() as conn:
        ok = kbd.heartbeat_worker(conn, args.task_id, note=getattr(args, "note", None),
                                 expected_run_id=_worker_run_id_for(args.task_id))
    return _ok_or_err(ok, f"cannot heartbeat {args.task_id} (not running?)",
                      f"Heartbeat recorded for {args.task_id}")


def _cmd_assignees(args: argparse.Namespace) -> int:
    with kbc.connect_closing() as conn:
        data = kb.known_assignees(conn)
    if _json_out(args, data):
        return 0
    if not data:
        print("(no assignees — create a profile with `hermes -p <name> setup`)")
        return 0
    print(f"{'NAME':20s}  {'ON DISK':8s}  COUNTS")
    for entry in data:
        on_disk = "yes" if entry["on_disk"] else "no"
        print(f"{entry['name']:20s}  {on_disk:8s}  {_fmt_counts(entry['counts'] or {}, '(idle)')}")
    return 0


def _cmd_create(args: argparse.Namespace) -> int:
    from agent.delegation_context import is_dispatcher_owned_worker_context

    body = args.body
    body_file = getattr(args, "body_file", None)
    if body is not None and body_file is not None:
        return _err("kanban: --body and --body-file are mutually exclusive", 2)
    if body_file is not None:
        try:
            body = sys.stdin.read() if body_file == "-" else Path(body_file).read_text(encoding="utf-8-sig")
        except OSError as exc:
            return _err(f"kanban: --body-file: {exc}", 2)

    try:
        ws_kind, ws_path = _parse_workspace_flag(args.workspace)
        branch_name = _parse_branch_flag(getattr(args, "branch", None))
    except argparse.ArgumentTypeError as exc:
        return _err(f"kanban: {exc}", 2)
    if branch_name and ws_kind != "worktree":
        return _err("kanban: --branch is only valid with --workspace worktree", 2)
    try:
        max_runtime = _parse_duration(getattr(args, "max_runtime", None))
    except ValueError as exc:
        return _err(f"kanban: --max-runtime: {exc}", 2)
    max_retries = getattr(args, "max_retries", None)
    if max_retries is not None and max_retries < 1:
        return _err(f"kanban: --max-retries must be >= 1 (got {max_retries}); "
                    "use 1 to trip on the first failure.", 2)
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(
            conn, title=args.title, body=body, assignee=args.assignee,
            created_by=args.created_by or _profile_author(),
            workspace_kind=ws_kind, workspace_path=ws_path, branch_name=branch_name,
            project_id=getattr(args, "project", None), tenant=args.tenant, priority=args.priority,
            parents=tuple(args.parent or ()), triage=bool(getattr(args, "triage", False)),
            idempotency_key=getattr(args, "idempotency_key", None),
            max_runtime_seconds=max_runtime, skills=getattr(args, "skills", None) or None,
            max_retries=max_retries, model_override=getattr(args, "model_override", None),
            provider_override=getattr(args, "provider_override", None),
            goal_mode=bool(getattr(args, "goal_mode", False)),
            goal_max_turns=getattr(args, "goal_max_turns", None),
            completion_contract=getattr(args, "completion_contract", None),
            operator_review=getattr(args, "operator_review", False),
            initial_status=getattr(args, "initial_status", "running"),
            creator_task_id=(os.environ.get("HERMES_KANBAN_TASK")
                             if is_dispatcher_owned_worker_context() else None),
        )
        task = kb.get_task(conn, task_id)
    if getattr(args, "json", False):
        _print_json(_task_to_dict(task))
    else:
        print(f"Created {task_id}  ({task.status}, assignee={task.assignee or '-'})")
        # Warn only for ready+assigned tasks that would sit without a dispatcher (triage/todo idle
        # by design, unassigned can't dispatch); skipped under --json so stdout stays parseable.
        if task.status == "ready" and task.assignee:
            running, message = _check_dispatcher_presence()
            if not running and message:
                print(f"\n⚠  {message}", file=sys.stderr)
    return 0


def _cmd_swarm(args: argparse.Namespace) -> int:
    from agent.delegation_context import is_dispatcher_owned_worker_context
    try:
        workers = [ks.parse_worker_arg(raw) for raw in (args.worker or [])]
    except ValueError as exc:
        return _err(f"kanban swarm: {exc}", 2)
    if not workers:
        return _err("kanban swarm: at least one --worker is required", 2)
    with kbc.connect_closing() as conn:
        created = ks.create_swarm(
            conn, goal=args.goal, workers=workers, verifier_assignee=args.verifier,
            synthesizer_assignee=args.synthesizer, tenant=_document_query_tenant(args), max_parallel=args.max_parallel,
            creator_task_id=os.environ.get("HERMES_KANBAN_TASK") if is_dispatcher_owned_worker_context() else None,
            created_by=args.created_by or _profile_author(), priority=args.priority,
            idempotency_key=getattr(args, "idempotency_key", None),
        )
    if getattr(args, "json", False):
        _print_json(created.as_dict())
    else:
        print(f"Swarm root: {created.root_id}\n"
              "Workers: " + ", ".join(created.worker_ids) + "\n"
              f"Verifier: {created.verifier_id}\n"
              f"Synthesizer: {created.synthesizer_id}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    assignee = args.assignee
    if args.mine and not assignee:
        assignee = _profile_author()
    with kbc.connect_closing() as conn:
        # Cheap mini-dispatch so list reflects dependencies cleared since the last tick.
        kb.recompute_ready(conn)
        tasks = kb.list_tasks(
            conn, assignee=assignee, status=args.status, tenant=args.tenant, session_id=args.session,
            include_archived=args.archived, order_by=getattr(args, "sort", None),
            workflow_template_id=args.workflow_template_id, current_step_key=args.current_step_key,
        )
    if _json_out(args, [_task_to_dict(t) for t in tasks]):
        return 0
    # Passive discoverability: only multi-board users see which board this is.
    try:
        all_boards = kb.list_boards(include_archived=False)
    except Exception:
        all_boards = []
    if len(all_boards) > 1:
        other_count = len(all_boards) - 1
        print(f"Board: {kb.get_current_board()} ({other_count} other board{'s' if other_count != 1 else ''} — "
              f"`hermes kanban boards list`)\n")
    if not tasks:
        print("(no matching tasks)")
        return 0
    for t in tasks:
        print(_fmt_task_line(t))
    return 0


def _print_diagnostics(diags, indent: str, *, with_kind: bool) -> None:
    """Shared human rendering for ``show`` and ``diagnostics`` (suggested actions only)."""
    sev_marker = {"warning": "⚠", "error": "!!", "critical": "!!!"}
    for d in diags:
        head = f"{d.kind}: {d.title}" if with_kind else d.title
        print(f"{indent}{sev_marker.get(d.severity, '?')} [{d.severity}] {head}")
        if d.data:
            bits = [f"{k}={','.join(str(x) for x in v)}" if isinstance(v, list) else f"{k}={v}"
                    for k, v in d.data.items()]
            if bits:
                print(f"{indent}   data: {' | '.join(bits)}")
        for a in d.actions:
            if a.suggested:
                print(f"{indent}   → {a.label}")


def _print_section(title: str, lines) -> None:
    """Blank line, ``title``, then each line (``show`` body sections)."""
    print()
    print(title)
    for line in lines:
        print(line)


def _cmd_show(args: argparse.Namespace) -> int:
    rsk, rc = _run_state_kwargs(args, "show")
    if rc:
        return rc
    graph = None
    want_json = getattr(args, "json", False)
    with kbc.connect_closing() as conn:
        task = kb.get_task(conn, args.task_id)
        if not task:
            return _err(f"no such task: {args.task_id}")
        comments = kb.list_comments(conn, args.task_id)
        events = kb.list_events(conn, args.task_id)
        parents = kb.parent_ids(conn, args.task_id)
        children = kb.child_ids(conn, args.task_id)
        runs = kb.list_runs(conn, args.task_id, **rsk)
        # Workers hand off via task_runs.summary; tasks.result stays NULL unless set.
        latest_summary = kb.latest_summary(conn, args.task_id)
        if not want_json:
            graph = kb.task_graph_context(conn, task.id)

    if want_json:
        _print_json({
            "task": _task_to_dict(task), "latest_summary": latest_summary, "parents": parents, "children": children,
            "comments": [_obj_dict(c, ("author", "body", "created_at")) for c in comments],
            "events": [_obj_dict(e, ("kind", "work_state", "payload", "created_at", "run_id")) for e in events],
            "runs": [_obj_dict(r, _SHOW_RUN_FIELDS) for r in runs],
        })
        return 0

    def field(label: str, value) -> None:
        print(f"  {label + ':':<11}{value}")

    print(f"Task {task.id}: {task.title}")
    field("status", task.status)
    field("work state", task.work_state)
    field("assignee", task.assignee or "-")
    if task.tenant:
        field("tenant", task.tenant)
    field("workspace", f"{task.workspace_kind}" + (f" @ {task.workspace_path}" if task.workspace_path else ""))
    if task.branch_name:
        field("branch", task.branch_name)
    if task.skills:
        field("skills", ", ".join(task.skills))
    if task.model_override:
        _prov = f" (provider: {task.provider_override})" if task.provider_override else ""
        field("model", f"{task.model_override}{_prov}")
    # Effective retry threshold (task > config > default) explains auto-blocks.
    if task.max_retries is not None:
        print(f"  max-retries: {task.max_retries} (task)")
    else:
        cfg_val = _kanban_config().get("failure_limit")
        if cfg_val is not None and int(cfg_val) != kb.DEFAULT_FAILURE_LIMIT:
            print(f"  max-retries: {int(cfg_val)} (config kanban.failure_limit)")
        else:
            print(f"  max-retries: {kb.DEFAULT_FAILURE_LIMIT} (default)")
    field("created", f"{_fmt_ts(task.created_at)} by {task.created_by or '-'}")

    # Diagnostics up top so CLI users see distress signals before scrolling.
    from hermes_cli import kanban_diagnostics as kd
    diags = kd.compute_task_diagnostics(task, events, runs, graph=graph)
    if diags:
        print(f"\n  Diagnostics ({len(diags)}):")
        _print_diagnostics(diags, "    ", with_kind=False)
    if task.started_at:
        field("started", _fmt_ts(task.started_at))
    if task.completed_at:
        field("completed", _fmt_ts(task.completed_at))
    if parents:
        field("parents", ", ".join(parents))
    if children:
        field("children", ", ".join(children))
    if task.body:
        _print_section("Body:", [task.body])
    if task.result:
        _print_section("Result:", [task.result])
    elif latest_summary:
        _print_section("Latest summary:", [latest_summary])
    if comments:
        _print_section(f"Comments ({len(comments)}):",
                       (f"  [{_fmt_ts(c.created_at)}] {c.author}: {c.body}" for c in comments))
    if events:
        _print_section(f"Events ({len(events)}):", (
            f"  [{_fmt_ts(e.created_at)}]{f' [run {e.run_id}]' if e.run_id else ''} {e.kind}"
            + (f" [{e.work_state}]" if e.work_state else "")
            + (f" {e.payload}" if e.payload else "") for e in events[-20:]))
    if runs:
        print()
        print(f"Runs ({len(runs)}):")
        for r in runs:
            # Clamp to 0 so NTP backward-jumps don't print negative seconds.
            elapsed = max(0, r.ended_at - r.started_at) if r.ended_at else None
            el = f"{elapsed}s" if elapsed is not None else "active"
            outcome = r.outcome or r.status or "active"
            print(f"  #{r.id:<3} {outcome:<12} [{r.work_state}] @{r.profile or '-'}  {el}  {_fmt_ts(r.started_at)}")
            if r.summary:
                print(f"        → {r.summary.splitlines()[0][:160]}")
            if r.error:
                print(f"        ! {r.error.splitlines()[0][:160]}")
    return 0


def _cmd_assign(args: argparse.Namespace) -> int:
    profile = _none_profile(args.profile)
    with kbc.connect_closing() as conn:
        ok = kb.assign_task(conn, args.task_id, profile)
    return _ok_or_err(ok, f"no such task: {args.task_id}",
                      f"Assigned {args.task_id} to {profile or '(unassigned)'}")


def _cmd_set_model(args: argparse.Namespace) -> int:
    model = args.model
    if model is not None and model.lower() in {"none", "-", "null", ""}:
        model = None
    provider = getattr(args, "provider", None)
    try:
        with kbc.connect_closing() as conn:
            ok = kb.set_model_override(conn, args.task_id, model, provider=provider)
    except (ValueError, RuntimeError) as exc:
        return _err(f"kanban: {exc}", 2)
    if not ok:
        return _err(f"no such task: {args.task_id}")
    if model:
        label = f"{provider}:{model}" if provider else model
        print(f"Set model override on {args.task_id}: {label} (applies on next dispatch)")
    else:
        print(f"Cleared model override on {args.task_id} (worker uses its profile default)")
    return 0


def _cmd_reclaim(args: argparse.Namespace) -> int:
    with kbc.connect_closing() as conn:
        ok = kb.reclaim_task(conn, args.task_id, reason=getattr(args, "reason", None))
    return _ok_or_err(ok, f"cannot reclaim {args.task_id} (not running or unknown id)",
                      f"Reclaimed {args.task_id}")


def _cmd_reassign(args: argparse.Namespace) -> int:
    profile = _none_profile(args.profile)
    reclaim = bool(getattr(args, "reclaim", False))
    with kbc.connect_closing() as conn:
        ok = kb.reassign_task(conn, args.task_id, profile, reclaim_first=reclaim, reason=getattr(args, "reason", None))
    return _ok_or_err(
        ok,
        f"cannot reassign {args.task_id} (unknown id, or still running — pass --reclaim to release first)",
        f"Reassigned {args.task_id} to {profile or '(unassigned)'}" + (" (claim reclaimed)" if reclaim else ""),
    )


def _rows_by_task(conn, table: str, ids: list[str]) -> dict[str, list]:
    """``{task_id: [rows ordered by id]}`` for every id (empty list when none)."""
    by = {i: [] for i in ids}
    placeholders = ",".join(["?"] * len(ids))
    for row in conn.execute(f"SELECT * FROM {table} WHERE task_id IN ({placeholders}) ORDER BY id", tuple(ids)):
        by.setdefault(row["task_id"], []).append(row)
    return by


def _cmd_diagnostics(args: argparse.Namespace) -> int:
    """List active diagnostics on the board via the same rule engine the dashboard uses."""
    from hermes_cli import kanban_diagnostics as kd
    # Honour kanban.default_assignee as the fallback for unassigned ready tasks (#27145),
    # kanban.max_in_progress as the global concurrency cap (#33488), kanban.max_in_progress_per_profile as
    # the per-profile cap (#21582), and kanban.max_spawn as the per-tick spawn limit (#28805). Same
    # semantics as the gateway dispatch path so behavior matches whether the user runs the CLI directly or
    # relies on the gateway-embedded dispatcher.
    from hermes_cli.config import load_config

    diag_config = kd.config_from_runtime_config(load_config())

    with kbc.connect_closing() as conn:
        # Either one-task mode or fleet mode.
        if getattr(args, "task", None):
            task = kb.get_task(conn, args.task)
            if task is None:
                return _err(f"no such task: {args.task}")
            diags_by_task = {args.task: kd.compute_task_diagnostics(
                task, kb.list_events(conn, args.task), kb.list_runs(conn, args.task),
                graph=kb.task_graph_context(conn, args.task), config=diag_config)}
        else:
            # Fleet mode: pull all non-archived tasks + their events/runs.
            rows = list(conn.execute("SELECT * FROM tasks WHERE status != 'archived'").fetchall())
            ids = [r["id"] for r in rows]
            diags_by_task = {}
            if ids:
                ev_by = _rows_by_task(conn, "task_events", ids)
                run_by = _rows_by_task(conn, "task_runs", ids)
                graph_by = kb.task_graph_contexts(conn, ids)
                for r in rows:
                    tid = r["id"]
                    dl = kd.compute_task_diagnostics(r, ev_by.get(tid, []), run_by.get(tid, []),
                                                     graph=graph_by.get(tid), config=diag_config)
                    if dl:
                        diags_by_task[tid] = dl

        sev = getattr(args, "severity", None)
        if sev:
            floor = kd.SEVERITY_ORDER.index(sev)
            diags_by_task = {tid: kept for tid, dl in diags_by_task.items()
                             if (kept := [d for d in dl if kd.SEVERITY_ORDER.index(d.severity) >= floor])}

        # Map task_id → title/status/assignee for the table output.
        meta: dict[str, dict] = {}
        if diags_by_task:
            placeholders = ",".join(["?"] * len(diags_by_task))
            for r in conn.execute(f"SELECT id, title, status, assignee FROM tasks WHERE id IN ({placeholders})",
                                  tuple(diags_by_task.keys())):
                meta[r["id"]] = {k: r[k] for k in ("title", "status", "assignee")}

    # What this home believes it may claim on a shared board (#113620).
    allowlist = kbd.dispatch_profile_allowlist_summary()

    if getattr(args, "json", False):
        # Per-task rows unchanged; the home-scope allowlist rides as a trailing row
        # (task_id null) so existing `payload[0]["diagnostics"]` consumers keep working.
        _print_json([{"task_id": tid, **meta.get(tid, {}), "diagnostics": [d.to_dict() for d in dl]}
                     for tid, dl in diags_by_task.items()]
                    + [{"task_id": None, "dispatch_profiles": allowlist, "diagnostics": []}])
        return 0

    print(f"kanban.dispatch_profiles: {allowlist}")
    if not diags_by_task:
        print("No active diagnostics on this board.")
        return 0

    total = sum(len(dl) for dl in diags_by_task.values())
    print(f"{total} active diagnostic(s) across {len(diags_by_task)} task(s):\n")
    for tid, dl in diags_by_task.items():
        m = meta.get(tid, {})
        print(f"  {tid}  {m.get('status') or '?':8s}  @{m.get('assignee') or '(unassigned)':18s}  "
              f"{m.get('title') or '(untitled)'}")
        _print_diagnostics(dl, "    ", with_kind=True)
        print()
    return 0


def _cmd_link(args: argparse.Namespace) -> int:
    # A worker linking its own running card (dependency-block handoff) proves
    # ownership with its run id; linking a foreign task never needs one.
    expected_child_run_id = (
        _worker_run_id_for(args.child_id)
        if args.child_id == os.environ.get("HERMES_KANBAN_TASK") else None)
    with kbc.connect_closing() as conn:
        gated = kb.link_tasks(conn, args.parent_id, args.child_id,
                              expected_child_run_id=expected_child_run_id)
    print(f"Linked {args.parent_id} -> {args.child_id}")
    if gated:
        print(
            f"Note: {args.child_id} was ready and is now todo — parent "
            f"{args.parent_id} is not done yet. The ready -> running claim "
            f"re-checks parents, so the child only runs after the parent "
            f"completes; use `hermes kanban unlink {args.parent_id} {args.child_id}` "
            f"to run it now."
        )
    return 0


def _cmd_unlink(args: argparse.Namespace) -> int:
    with kbc.connect_closing() as conn:
        ok = kb.unlink_tasks(conn, args.parent_id, args.child_id)
    return _ok_or_err(ok, f"No such link: {args.parent_id} -> {args.child_id}",
                      f"Unlinked {args.parent_id} -> {args.child_id}")


def _cmd_claim(args: argparse.Namespace) -> int:
    with kbc.connect_closing() as conn:
        task = kb.claim_task(conn, args.task_id, ttl_seconds=args.ttl)
        if task is None:
            existing = kb.get_task(conn, args.task_id)
            if existing is None:
                return _err(f"no such task: {args.task_id}")
            return _err(f"cannot claim {args.task_id}: status={existing.status} "
                        f"lock={existing.claim_lock or '(none)'}")
        workspace = kbw.resolve_workspace(task)
        kbw.set_workspace_path(conn, task.id, str(workspace))
    print(f"Claimed {task.id}\nWorkspace: {workspace}")
    return 0


def _cmd_comment(args: argparse.Namespace) -> int:
    body = " ".join(args.text).strip()
    if args.max_len is not None:
        if args.max_len < 1:
            return _err("kanban: --max-len must be positive", 2)
        if len(body) > args.max_len:
            suffix = f"\n\n[trimmed to {args.max_len} chars by --max-len]"
            body = body[: max(0, args.max_len - len(suffix))].rstrip() + suffix
    author = args.author or _profile_author()
    with kbc.connect_closing() as conn:
        kb.add_comment(conn, args.task_id, author, body)
    print(f"Comment added to {args.task_id}")
    return 0


def _cmd_attach(args: argparse.Namespace) -> int:
    """Attach a local file via the shared ``store_attachment_bytes`` path (same 25 MB cap and name
    sanitisation as the dashboard upload and agent tool)."""
    import mimetypes
    _worker_run_id_for(args.task_id)

    src = Path(args.path).expanduser()
    if not src.is_file():
        return _err(f"kanban: no such file: {src}")
    data = src.read_bytes()
    name = args.name or src.name
    content_type = args.content_type or mimetypes.guess_type(name)[0]
    uploaded_by = args.author or _profile_author()
    try:
        with kbc.connect_closing() as conn:
            att_id = kb.store_attachment_bytes(conn, args.task_id, name, data, content_type=content_type,
                                               uploaded_by=uploaded_by)
    except kb.AttachmentTooLarge as exc:
        return _err(f"kanban: {exc}")
    print(f"Attached {name} to {args.task_id} (attachment {att_id}, {len(data)} bytes)")
    return 0


def _cmd_attachments(args: argparse.Namespace) -> int:
    with kbc.connect_closing() as conn:
        if kb.get_task(conn, args.task_id) is None:
            return _err(f"no such task: {args.task_id}")
        atts = kb.list_attachments(conn, args.task_id)
    if _json_out(args, [_obj_dict(a, _ATTACHMENT_FIELDS) for a in atts], ascii=True):
        return 0
    if not atts:
        print(f"No attachments on {args.task_id}")
        return 0
    print(f"Attachments on {args.task_id}:")
    for a in atts:
        ct = a.content_type or "-"
        print(f"  [{a.id}] {a.filename}  ({a.size} bytes, {ct}, by {a.uploaded_by or '-'})")
        print(f"        {a.stored_path}")
    return 0


def _cmd_attach_rm(args: argparse.Namespace) -> int:
    with kbc.connect_closing() as conn:
        removed = kb.delete_attachment(conn, args.attachment_id)
    if removed is None:
        return _err(f"no such attachment: {args.attachment_id}")
    print(f"Deleted attachment {args.attachment_id} ({removed.filename}) from {removed.task_id}")
    return 0


def _worker_run_id_for(task_id: str) -> Optional[int]:
    env_tid = os.environ.get("HERMES_KANBAN_TASK")
    if env_tid and env_tid != task_id:
        raise ValueError(f"worker is scoped to task {env_tid}; refusing to mutate {task_id}")
    raw = os.environ.get("HERMES_KANBAN_RUN_ID")
    if os.environ.get("HERMES_KANBAN_TASK") != task_id or not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


@local_model_scope()
def _goal_mode_handoff_rejection(task: Optional[kb.Task], evidence: str):
    """Goal judge for every terminal worker handoff (including review).

    Returns ``(verdict, reason_or_None)``: ``"done"`` allows; ``"blocked"`` = judge ruled the goal
    unachievable; ``"continue"``/``"wait"`` reject with the judge's reason. Judge failures allow
    the handoff (logged).

    See #100954.
    ``{"done", None}`` means the judge allows the handoff; anything else is a rejection whose verdict
    disambiguates the guidance the caller gives the worker (``continue`` = not done yet, ``blocked`` =
    judged unachievable — see #100954).
    """
    if task is None or not task.goal_mode:
        return ("done", None)
    from hermes_cli.goals import LOCAL_JUDGE_DEFERRED, judge_goal
    try:
        from agent.auxiliary_client import get_text_auxiliary_client

        client, model = get_text_auxiliary_client("goal_judge")
    except ModelRouteDenied:
        return ("deferred", LOCAL_JUDGE_DEFERRED)
    except Exception:
        client, model = None, None
    if client is None or not model:
        return ("done", None)

    verdict, reason, transport_failed = "done", "", False
    try:
        # Headless handoff checks run outside any agent turn: bind the per-task relay-affinity
        # scope (mirrors kanban_specify) so the relay does not reject the judge call (#113669).
        from agent.portal_tags import get_affinity_scope, reset_affinity_scope, set_affinity_scope
        affinity_token = None if get_affinity_scope() else set_affinity_scope(f"kanban:{task.id}")
        try:
            verdict, reason, _, _, transport_failed = judge_goal(
                goal=f"{task.title}\n\n{task.body or ''}".strip(),
                last_response=evidence.strip())
        finally:
            if affinity_token is not None:
                reset_affinity_scope(affinity_token)
    except Exception as judge_exc:
        import logging as _logging

        _logging.getLogger(__name__).warning("goal judge check failed, allowing lifecycle handoff: %s",
                                             judge_exc, exc_info=True)
    if verdict == "deferred":
        return (verdict, reason)
    if transport_failed:
        # ``judge_goal`` fails open to ``continue`` on transport errors (relay 400, auth, timeout);
        # an unreachable judge is not a human "not done" and must not reject the handoff (#83610).
        import logging as _logging

        _logging.getLogger(__name__).warning("goal judge unreachable (%s), allowing lifecycle handoff", reason)
        return ("done", None)
    return (verdict, None if verdict == "done" else reason)


def _goal_gate_error(conn, tid: str, evidence: str, handoff: str, blocked_hint: str,
                     continue_hint: str) -> Optional[str]:
    """Goal-mode judge gate shared by ``complete`` / ``request-review`` (mirrors tools/kanban_tools.py);
    applied to every terminal handoff so request-review can't bypass it. Returns the error line, or
    None to allow."""
    verdict, rejection = _goal_mode_handoff_rejection(kb.get_task(conn, tid), evidence)
    if verdict == "deferred":
        return f"kanban: goal {handoff} of {tid} deferred: {rejection}"
    if verdict == "blocked":
        return (f"kanban: goal {handoff} of {tid} rejected: judge ruled "
                f"the goal unachievable — {rejection}. {blocked_hint}")
    if rejection is not None:
        return f"kanban: goal {handoff} of {tid} rejected by judge: {rejection}. {continue_hint}"
    return None


def _cmd_completion_review(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_operator_review import proposal, snapshot
    with kbc.connect_closing() as conn, kbc.write_txn(conn):
        review = snapshot(conn, args.task_id)
    _print_json(proposal(review, args.fleet_id, args.key_id), ascii=True)
    return 0


def _cmd_find_document_sources(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_document_sources import find_sources

    _print_json(find_sources(args.directory, args.query, args.limit), ascii=True)
    return 0


def _cmd_import_document_source(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_document_sources import import_source

    _worker_run_id_for(args.task_id)
    with kbc.connect_closing() as conn:
        receipt = import_source(conn, args.task_id, args.directory, args.path, _profile_author())
    _print_json(receipt, ascii=True)
    return 0


def _cmd_import_test_evidence(args):
    from hermes_cli.kanban_document_evidence import import_evidence

    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Select test evidence from an operator session")
    with kbc.connect_closing() as conn:
        receipt = import_evidence(conn, args.task_id, args.environment, args.report, args.classname,
                                  args.case, args.capture, _profile_author(), pinned_tenant=os.environ.get("HERMES_TENANT"))
    _print_json(receipt, ascii=True)
    return 0


def _graph_file_session():
    from hermes_cli.kanban_graph_sources import GraphFiles

    if sys.stdin.isatty():
        raise ValueError("Pipe a delegated Graph access token into this command")
    raw = sys.stdin.buffer.read(65537)
    if len(raw) > 65536:
        raise ValueError("Graph access token exceeds the input limit")
    return GraphFiles(raw.decode("utf-8-sig").strip())


def _cmd_find_drive_sources(args: argparse.Namespace) -> int:
    graph = _graph_file_session()
    _print_json(graph.search(args.query, drive=args.drive, site=args.site, limit=args.limit), ascii=True)
    return 0


def _cmd_import_drive_source(args: argparse.Namespace) -> int:
    _worker_run_id_for(args.task_id)
    graph = _graph_file_session()
    with kbc.connect_closing() as conn:
        receipt = graph.capture(conn, args.task_id, args.drive_id, args.item_id, args.etag, _profile_author())
    _print_json(receipt, ascii=True)
    return 0


def _cmd_meeting_times(args):
    from hermes_cli.kanban_meeting_times import card_candidates, review_meeting_times
    pinned = os.environ.get("HERMES_TENANT")
    if os.environ.get("HERMES_KANBAN_TASK") or (pinned and args.tenant != pinned):
        raise ValueError("Use an operator session in the selected tenant")
    if args.kanban_action == "find-meeting-times":
        review_meeting_times(_graph_file_session, kbc.connect_closing, args.tenant, args.share_with_task)
    else:
        with kbc.connect_closing() as conn:
            conn.execute("BEGIN")
            _print_json(card_candidates(conn, args.task_id, args.tenant), ascii=True)
    return 0


def _cmd_personal_mail(args):
    from hermes_cli.kanban_personal_mail import drafts, review
    pinned = os.environ.get("HERMES_TENANT")
    if os.environ.get("HERMES_KANBAN_TASK") or (pinned and args.tenant != pinned):
        raise ValueError("Use an operator session in the selected tenant")
    if args.kanban_action == "review-personal-mail":
        review(_graph_file_session, kbc.connect_closing, args)
    else:
        with kbc.connect_closing() as conn:
            conn.execute("BEGIN")
            _print_json(drafts(conn, args.task_id, args.tenant), ascii=True)
    return 0


def _cmd_review_support_inquiry(args):
    from hermes_cli.kanban_support_intake import review
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Review original customer mail in an operator terminal")
    _support_tenant(args)
    review(_graph_file_session, kbc.connect_closing, args)
    return 0


def _cmd_find_outlook_mail(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_outlook_sources import OutlookSources

    outlook = OutlookSources(_graph_file_session())
    _print_json(outlook.find_mail(args.query, args.limit), ascii=True)
    return 0


def _cmd_todo_lists(args):
    from hermes_cli.kanban_todo import ToDoSources
    _print_json(ToDoSources(_graph_file_session()).lists(args.limit), ascii=True)
    return 0


def _cmd_todo_tasks(args):
    from hermes_cli.kanban_todo import ToDoSources
    _print_json(ToDoSources(_graph_file_session()).tasks(args.user_id, args.list_id, args.limit), ascii=True)
    return 0


def _cmd_planner_tasks(args):
    from hermes_cli.kanban_planner import PlannerSources
    _print_json(PlannerSources(_graph_file_session()).assigned_tasks(args.limit), ascii=True)
    return 0


def _cmd_track_planner(args):
    from hermes_cli.kanban_commitments import track_external_task
    from hermes_cli.kanban_planner import PlannerSources
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Personal work intake requires an orchestrator or an operator session")
    planner = PlannerSources(_graph_file_session())
    task = planner.selection(args.user_id, args.plan_id, args.item_id, args.revision)
    evidence = {key: task[key] for key in ("title", "bucket_id", "due_at", "priority", "percent_complete")}
    evidence["assigned_to_signed_in_user"] = True
    with kbc.connect_closing() as conn:
        result = track_external_task(conn, "microsoft-planner", args.user_id, args.plan_id, task, evidence,
                                     tenant=args.tenant, disposition=args.disposition, category=args.category,
                                     link=args.task_id)
    _print_json(result, ascii=True)
    return 0


def _cmd_track_todo(args):
    from hermes_cli.kanban_todo import ToDoSources, track_selection
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Personal work intake requires an orchestrator or an operator session")
    todo = ToDoSources(_graph_file_session())
    selected = todo.selection(args.user_id, args.list_id, args.item_id, args.revision)
    with kbc.connect_closing() as conn:
        result = track_selection(conn, args.user_id, args.list_id, selected, tenant=args.tenant,
                                 disposition=args.disposition, category=args.category, link=args.task_id)
    _print_json(result, ascii=True)
    return 0


def _cmd_review_outlook_work(args):
    from hermes_cli.kanban_outlook_work import review_in_terminal

    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Personal Outlook intake requires an operator session")
    review_in_terminal(_graph_file_session, kbc.connect_closing, args.kind, args.tenant)
    return 0


def _cmd_inspect_outlook_work(args):
    from hermes_cli.kanban_outlook_work import inspect_selection
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Select the Outlook source in an operator session")
    _print_json(inspect_selection(_graph_file_session(), args), ascii=True)
    return 0


def _cmd_track_outlook_work(args):
    from hermes_cli.kanban_outlook_work import inspect_selection, read_actions, track_actions
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Personal Outlook intake requires an operator session")
    request = read_actions(args.actions_file)
    selected = inspect_selection(_graph_file_session(), args)
    with kbc.connect_closing() as conn:
        receipt = track_actions(conn, selected, request)
    _print_json(receipt, ascii=True)
    return 0


def _cmd_review_teams_work(args):
    from hermes_cli.kanban_teams_work import review_teams_work
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Personal Teams intake requires an operator session")
    review_teams_work(_graph_file_session, kbc.connect_closing, args)
    return 0


def _cmd_find_teams_transcripts(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_teams_transcripts import TeamsTranscripts

    teams = TeamsTranscripts(_graph_file_session())
    _print_json(teams.find(args.meeting, args.join_id, args.limit), ascii=True)
    return 0


def _cmd_import_teams_transcript(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_teams_transcripts import TeamsTranscripts

    _worker_run_id_for(args.task_id)
    teams = TeamsTranscripts(_graph_file_session())
    with kbc.connect_closing() as conn:
        receipt = teams.capture(conn, args.task_id, args.user_id, args.meeting_id, args.transcript_id,
                                args.representation, _profile_author())
    _print_json(receipt, ascii=True)
    return 0


def _cmd_find_outlook_meetings(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_outlook_sources import OutlookSources

    outlook = OutlookSources(_graph_file_session())
    _print_json(outlook.find_meetings(args.start, args.end, args.subject, args.limit), ascii=True)
    return 0


def _cmd_import_outlook_source(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_outlook_sources import OutlookSources

    _worker_run_id_for(args.task_id)
    outlook = OutlookSources(_graph_file_session())
    with kbc.connect_closing() as conn:
        receipt = outlook.capture(conn, args.task_id, args.kind, args.mailbox_id, args.item_id,
                                  args.change_key, _profile_author())
    _print_json(receipt, ascii=True)
    return 0


def _cmd_project_history(args):
    from hermes_cli.kanban_project_history import browse, link_work, project_scope, record

    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Open the project history in an operator session")
    pinned = os.environ.get("HERMES_TENANT")
    if pinned and args.tenant != pinned:
        raise ValueError("Select the assigned tenant")
    scope = project_scope(args.tenant, args.customer, args.project)
    if args.kanban_action == "inspect-project-pr":
        from hermes_cli.kanban_project_pull_request import inspect
        result = inspect(args.workspace, args.pull_request, scope, _profile_author())
    elif args.kanban_action == "record-project-entry":
        data = _work_input()
        author = _profile_author()
        reviewed = None
        selection = [getattr(args, key, None) for key in ("workspace", "pull_request", "pr_revision")]
        if any(value is not None for value in selection):
            if not all(selection):
                raise ValueError("Supply workspace, pull request and the reviewed PR revision together.")
            from hermes_cli.kanban_project_pull_request import inspect
            reviewed = inspect(args.workspace, args.pull_request, scope, author)
            if reviewed["revision"] != args.pr_revision:
                raise ValueError("The selected PR, checkout, identity or project changed. Inspect the PR again.")
        with kbc.connect_closing() as conn:
            result = record(conn, scope, data, author, reviewed_pr=reviewed)
    elif args.kanban_action == "link-work-project-entry":
        with kbc.connect_closing() as conn:
            result = link_work(conn, scope, args.task_id, args.entry_key, args.bind_task, _profile_author())
    else:
        with kbc.connect_closing() as conn:
            result = browse(conn, scope, kind=args.kind, key=args.key, current=args.current,
                            before=args.before, limit=args.limit)
    _print_json(result, ascii=True)
    return 0


def _work_input():
    if sys.stdin.isatty():
        raise ValueError("Supply a JSON object on standard input")
    data = sys.stdin.buffer.read(65537)
    if len(data) > 65536:
        raise ValueError("Work input exceeds 64 KiB")
    return json.loads(data.decode("utf-8-sig"))


def _cmd_track_work(args):
    from hermes_cli.kanban_commitments import track
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Personal work intake requires an orchestrator or an operator session")
    data = _work_input()
    with kbc.connect_closing() as conn:
        _print_json(track(conn, data), ascii=True)
    return 0


def _cmd_work_brief(args):
    from hermes_cli.kanban_commitments import briefing
    pinned = os.environ.get("HERMES_TENANT")
    if pinned and args.tenant and args.tenant != pinned:
        raise ValueError("Use the assigned tenant")
    with kbc.connect_closing() as conn:
        conn.execute("BEGIN")
        _print_json(briefing(conn, tenant=args.tenant or pinned, horizon_hours=args.hours,
                            history_days=getattr(args, "history_days", None), include_projects=True,
                            explain_task=getattr(args, "explain_task", None),
                            suggestion_key=getattr(args, "suggestion_key", None)), ascii=True)
    return 0


def _cmd_prepare_work_document(args):
    from hermes_cli.kanban_work_documents import prepare
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Prepare a personal document from an operator session")
    pinned = os.environ.get("HERMES_TENANT")
    if pinned and args.tenant and args.tenant != pinned:
        raise ValueError("Use the assigned tenant")
    with kbc.connect_closing() as conn:
        _print_json(prepare(conn, args.task_id, args.proposal, args.tenant or pinned), ascii=True)
    return 0


def _cmd_work_attention(args):
    from hermes_cli import kanban_attention as attention
    digest_at = getattr(args, "digest_at", None)
    remind_minutes = getattr(args, "remind_after_minutes", None)
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Open personal attention controls from the operator session")
    with kbc.connect_closing() as conn:
        if args.kanban_action == "work-presence":
            result = attention.set_presence(conn, args.tenant, args.mode, args.until)
        elif args.kanban_action == "work-feedback":
            result = attention.respond(conn, args.tenant, args.task_id, args.key, args.reaction, args.until)
        elif args.kanban_action == "work-attention-report":
            conn.execute("BEGIN")
            result = attention.report(conn, args.tenant, args.days)
        elif args.kanban_action == "work-attention-calendar":
            from hermes_cli import kanban_attention_calendar as calendar
            from hermes_cli.kanban_outlook_sources import _timestamp
            if bool(args.clear) == bool(args.until):
                raise ValueError("Choose either --until with an end time or --clear")
            if args.clear:
                if args.for_planning:
                    raise ValueError("--for-planning applies to a calendar refresh")
                result = calendar.clear(conn, _document_query_tenant(args))
            else:
                end = _timestamp(args.until)
                result = calendar.refresh(conn, _document_query_tenant(args), end, _graph_file_session(),
                                          for_planning=args.for_planning)
        elif args.watch:
            try:
                def emit(item):
                    print(json.dumps(item, ensure_ascii=False), flush=True)

                if digest_at is not None:
                    from hermes_cli.kanban_attention_digest import watch
                    watch(conn, args.tenant, args.hours, digest_at, args.interval, emit, remind_minutes=remind_minutes)
                else:
                    if remind_minutes is not None:
                        raise ValueError("--remind-after-minutes requires --digest-at")
                    attention.watch(conn, args.tenant, args.hours, args.gap_minutes, args.interval, emit)
                print("Work attention watch stopped by the pause control.", file=sys.stderr)
            except KeyboardInterrupt:
                pass
            return 0
        else:
            if digest_at is not None or remind_minutes is not None:
                raise ValueError("--digest-at and --remind-after-minutes require --watch")
            conn.execute("BEGIN")
            result = attention.feed(conn, args.tenant, args.hours, args.gap_minutes)
    _print_json(result, ascii=True)
    return 0


def _cmd_work_plan_preferences(args):
    from hermes_cli.kanban_work_preferences import configure
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Manage scheduling preferences from the operator session")
    tenant = _document_query_tenant(args)
    with kbc.connect_closing() as conn:
        result = configure(conn, tenant, focus=args.focus, zone=args.zone, categories=args.category_order,
                           allocation=args.allocation, clear=args.clear)
    _print_json({"tenant": tenant, "preferences": result}, ascii=True)
    return 0


def _cmd_work_plan(args):
    from hermes_cli.kanban_outlook_sources import OutlookSources
    from hermes_cli.kanban_work_plan import personal_plan, planning_interval

    tenant = _document_query_tenant(args)
    start, end = planning_interval(args.start, args.end)
    periods = None
    if not args.saved_calendar:
        periods = list(OutlookSources(_graph_file_session()).busy_periods(start, end))
    elif os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Read saved personal availability from the operator session")
    with kbc.connect_closing() as conn:
        conn.execute("BEGIN")
        result = personal_plan(conn, tenant, start, end, live_periods=periods)
    _print_json(result, ascii=True)
    return 0


def _cmd_work_research(args):
    from hermes_cli.kanban_work_research import attach, run_once
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Manage official work research from an operator session")
    tenant = _document_query_tenant(args)
    if args.kanban_action == "refresh-work-research":
        result = run_once(scope=(kb.get_current_board(), tenant))
    else:
        with kbc.connect_closing() as conn:
            result = attach(conn, args.task_id, args.plan_id, args.topic_id, args.revision, tenant)
    _print_json(result, ascii=True)
    return 0


def _cmd_find_learn_docs(args):
    import asyncio
    from hermes_cli.kanban_learn import search
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Choose a public Microsoft Learn search query from the operator session")
    _print_json({"results": asyncio.run(search(args.query, args.limit))}, ascii=True)
    return 0


def _cmd_service_health_issues(args):
    from hermes_cli.kanban_service_health import ServiceHealth, ServiceHealthAccessError
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Select the Microsoft 365 organization from an operator session")
    issue_id = getattr(args, "issue_id", None)
    if issue_id is not None and args.limit is not None:
        raise ValueError("--limit applies only to a list. To inspect one notice, supply --issue-id alone.")
    service = ServiceHealth(_graph_file_session(), args.organization_id)
    if issue_id is None:
        result = service.issues(30 if args.limit is None else args.limit)
    else:
        try:
            issue = service.current_issue(issue_id)
        except ServiceHealthAccessError as exc:
            if exc.status == 404:
                raise ValueError("Issue not found or inaccessible in the verified Microsoft 365 organization (HTTP 404).") from None
            raise
        result = {"organization_id": service.organization, "user_id": service.user_id, "issue": issue}
    _print_json(result, ascii=True)
    return 0


def _cmd_check_service_health(args):
    from hermes_cli.kanban_service_health_followup import check
    from hermes_cli.kanban_support import customer_case, history
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Recheck tenant service health from an operator session")
    with kbc.connect_closing() as conn:
        conn.execute("BEGIN")
        customer_case(conn, args.task_id, args.tenant)
        entries = history(conn, args.task_id)
    _print_json({"task_id": args.task_id, "notices": check(entries, args.tenant, _graph_file_session)}, ascii=True)
    return 0


def _cmd_attach_service_health(args):
    from hermes_cli.kanban_service_health import ServiceHealth, case_organization, directory_id, record_issue
    from hermes_cli.kanban_support import customer_case

    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Select service health evidence from an operator session")
    organization = directory_id(args.organization_id)
    if case_organization(args.tenant) != organization:
        raise ValueError("The selected notification belongs to a different organization than the support case")
    with kbc.connect_closing() as conn:
        customer_case(conn, args.task_id, args.tenant)
        service = ServiceHealth(_graph_file_session(), organization)
        issue = service.selection(args.user_id, args.issue_id, args.revision)
        receipt = record_issue(conn, args.task_id, args.tenant, issue, args.claim)
    _print_json(receipt, ascii=True)
    return 0


def _cmd_inspect_learn_doc(args):
    from hermes_cli.kanban_learn_article import inspect_article
    _print_json(inspect_article(args.url), ascii=True)
    return 0


def _cmd_attach_learn_evidence(args):
    from hermes_cli.kanban_learn_article import inspect_article
    from hermes_cli.kanban_support import customer_case, record_entry
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Select Microsoft Learn evidence from the operator session")
    data = _work_input()
    if not isinstance(data, dict) or data.keys() - {"key", "claim", "summary"} or not {"key", "summary"} <= data.keys():
        raise ValueError("Supply key and summary, and optionally a claim, in a local JSON object")
    with kbc.connect_closing() as conn:
        customer_case(conn, args.task_id, args.tenant)
        article = inspect_article(args.url)
        if article["revision"] != args.revision:
            raise ValueError("The Learn article changed. Inspect the current revision before linking it.")
        data.update(kind="evidence", source_type="microsoft", reference=article["canonical_url"])
        receipt = record_entry(conn, args.task_id, args.tenant, data, learn_article=article)
    _print_json(receipt, ascii=True)
    return 0


def _cmd_check_learn_evidence(args):
    from hermes_cli.kanban_learn_review import checks
    from hermes_cli.kanban_support import customer_case, history
    with kbc.connect_closing() as conn:
        conn.execute("BEGIN")
        case = customer_case(conn, args.task_id, args.tenant)
        entries = history(conn, args.task_id)
    _print_json({"task_id": args.task_id, **checks(case, entries)}, ascii=True)
    return 0


def _cmd_review_learn_evidence(args):
    from hermes_cli.kanban_learn_review import review
    from hermes_cli.kanban_support import customer_case, history, record_entry
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Review Learn evidence from the operator session")
    data = _work_input()
    with kbc.connect_closing() as conn:
        conn.execute("BEGIN")
        case = customer_case(conn, args.task_id, args.tenant)
        entries = history(conn, args.task_id)
    assessment = review(case, entries, args.evidence_key, args.observation, args.decision)
    with kbc.connect_closing() as conn:
        receipt = record_entry(conn, args.task_id, args.tenant, data, learn_review=assessment)
    _print_json(receipt, ascii=True)
    return 0


def _support_tenant(args):
    pinned = os.environ.get("HERMES_TENANT")
    if pinned and args.tenant and pinned != args.tenant:
        raise ValueError("Use the assigned tenant")
    return args.tenant or pinned


def _cmd_support_information(args):
    from hermes_cli.kanban_support import customer_case, history, investigation, record_entry
    tenant = _support_tenant(args)
    _worker_run_id_for(args.task_id)
    event = None
    evidence = None
    if args.kanban_action == "ask-support-information":
        event = {"kind": "missing-information", "key": args.key, "summary": args.reason,
                 "question": args.question, "requested_from": args.contact}
    elif args.kanban_action == "mark-support-question-delivered":
        event = {"kind": "information-delivered", "key": args.key, "request_key": args.request,
                 "summary": args.summary, "reference": args.reference, "observed_at": args.observed_at}
    elif args.kanban_action == "receive-support-information":
        from hermes_cli.kanban_operator_review import review_digest
        keys = list(args.evidence or [])
        if bool(args.reference) != bool(args.source_type):
            raise ValueError("Provide both --reference and --source-type for newly received material")
        if args.reference:
            evidence_key = "received-" + review_digest([args.task_id, args.request, args.key])
            evidence = {"kind": "evidence", "key": evidence_key, "summary": args.summary,
                        "source_type": args.source_type, "reference": args.reference}
            keys.append(evidence_key)
        event = {"kind": "information-received", "key": args.key, "request_key": args.request, "summary": args.summary,
                 "received_from": args.contact, "observed_at": args.observed_at, "evidence_keys": keys}
    elif args.kanban_action == "resume-support-information":
        event = {"kind": "resume", "key": args.key, "request_key": args.request, "summary": args.reason,
                 "receipt_keys": args.receipt}
    with kbc.connect_closing() as conn:
        written = None
        if event:
            with kb.write_txn(conn):
                if evidence:
                    record_entry(conn, args.task_id, tenant, evidence, allow_nested=True)
                written = record_entry(conn, args.task_id, tenant, event, allow_nested=True)
        conn.execute("BEGIN")
        customer_case(conn, args.task_id, tenant)
        state = investigation(history(conn, args.task_id))
    questions = state["information_requests"]
    if event:
        selected = event.get("request_key", event["key"])
        questions = [q for q in questions if q["request_key"] == selected]
    _print_json({"task_id": args.task_id, "next_action": state["next_action"], "questions": questions,
                 **({"entry": written} if written else {})})
    return 0


def _cmd_support_hypotheses(args):
    from hermes_cli.kanban_support import record_entry
    from hermes_cli.kanban_support_brief import prepare_brief
    tenant = _support_tenant(args)
    _worker_run_id_for(args.task_id)
    with kbc.connect_closing() as conn:
        if args.kanban_action == "review-support-hypothesis":
            data = {"kind": "hypothesis-assessment", "key": args.key, "hypothesis_key": args.hypothesis,
                    "outcome": args.outcome, "summary": args.reason, "attempt_keys": args.attempt or [],
                    "evidence_keys": args.evidence or []}
            if args.unknown:
                data["remaining_question"] = args.unknown
            if args.replaces:
                data["replaces"] = args.replaces
            result = record_entry(conn, args.task_id, tenant, data)
        else:
            conn.execute("BEGIN")
            brief = prepare_brief(conn, args.task_id, tenant, [])
            result = {"task_id": args.task_id, "hypotheses": brief["hypothesis_assessments"]}
    _print_json(result)
    return 0


def _cmd_support_log(args):
    from hermes_cli.kanban_support import record_entry
    _worker_run_id_for(args.task_id)
    data = _work_input()
    with kbc.connect_closing() as conn:
        _print_json(record_entry(conn, args.task_id, _support_tenant(args), data), ascii=True)
    return 0


def _cmd_crm_correction(args):
    from hermes_cli.kanban_crm_corrections import correct, review
    pinned = os.environ.get("HERMES_TENANT")
    if os.environ.get("HERMES_KANBAN_TASK") or (pinned and args.tenant and args.tenant != pinned):
        raise ValueError("Review CRM corrections as the case operator in the selected tenant")
    tenant = args.tenant or pinned
    with kbc.connect_closing() as conn:
        if args.kanban_action == "support-crm-review":
            conn.execute("BEGIN")
            result = review(conn, args.task_id, tenant)
        else:
            data = _work_input()
            if args.preview:
                conn.execute("BEGIN")
            result = correct(conn, args.task_id, tenant, data, preview=args.preview)
    _print_json(result)
    return 0


def _cmd_support_estimate(args):
    from hermes_cli.kanban_support_crm import configure
    _worker_run_id_for(args.task_id)
    data = _work_input()
    with kbc.connect_closing() as conn:
        _print_json(configure(conn, args.task_id, args.tenant, data), ascii=True)
    return 0


def _cmd_support_sync_replies(args):
    from hermes_cli.kanban_crm_delivery import deliver, route_for
    from hermes_cli.kanban_outlook_sources import OutlookSources
    from hermes_cli.kanban_support import customer_case
    from hermes_cli.kanban_support_crm import _configuration, _require_source, accept_reply
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Run mailbox synchronization from the operator session")
    route = route_for(args.tenant)
    with kbc.connect_closing() as conn:
        case = customer_case(conn, args.task_id, args.tenant)
        config = _configuration(conn, args.task_id)
        _require_source(case, config["mailbox_id"], config["inquiry_id"])
        outlook = OutlookSources(_graph_file_session())
        updates = [accept_reply(conn, args.task_id, args.tenant, proof) for proof in
                   outlook.sent_replies(config["mailbox_id"], config["inquiry_id"], args.reply_id)]
        confirmed = deliver(conn, args.task_id, args.tenant, route) if route else []
    _print_json({"task_id": args.task_id, "results": updates, "confirmed_operations": confirmed}, ascii=True)
    return 0


def _cmd_support_crm_deliver(args):
    from hermes_cli.kanban_crm_delivery import deliver, preview, route_for
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Run CRM delivery from the operator session")
    if getattr(args, "preview", False):
        with kbc.connect_closing() as conn:
            conn.execute("BEGIN")
            _print_json(preview(conn, args.task_id, args.tenant), ascii=True)
        return 0
    route = route_for(args.tenant)
    if not route:
        raise ValueError("Configure a CRM bridge for the selected tenant first")
    with kbc.connect_closing() as conn:
        confirmed = deliver(conn, args.task_id, args.tenant, route)
    _print_json({"task_id": args.task_id, "confirmed_operations": confirmed}, ascii=True)
    return 0


def _cmd_support_status(args):
    from hermes_cli.kanban_support import support_status
    with kbc.connect_closing() as conn:
        conn.execute("BEGIN")
        _print_json(support_status(conn, args.task_id, args.tenant), ascii=True)
    return 0


def _cmd_support_brief(args):
    from hermes_cli.kanban_support_brief import prepare_brief

    with kbc.connect_closing() as conn:
        conn.execute("BEGIN")
        report = prepare_brief(conn, args.task_id, args.tenant, args.evidence)
    if args.reply_only:
        body = report["reply"]["body"]
        if not body:
            raise ValueError("Record a reply-draft or select customer-facing evidence with --evidence KEY")
        if report["reply"]["disputed_evidence"]:
            print("This draft cites disputed evidence. Review the competing positions in support-brief.", file=sys.stderr)
        if report["reply"]["scope_review"]:
            print("Check citation scope, attribution and validity in support-brief before reusing this wording.", file=sys.stderr)
        from utils.text import sanitize_display_text
        print(sanitize_display_text(body))
    else:
        _print_json(report)
    return 0


def _cmd_work_detail(args):
    from hermes_cli.kanban_commitments import detail
    from hermes_cli.kanban_project_history import linked_records
    from hermes_cli.kanban_work_history import card_measurements
    pinned = os.environ.get("HERMES_TENANT")
    if pinned and args.tenant and args.tenant != pinned:
        raise ValueError("Use the assigned tenant")
    tenant = args.tenant or pinned
    with kbc.connect_closing() as conn:
        conn.execute("BEGIN")
        card = detail(conn, args.task_id, tenant)
        card["measurements"] = card_measurements(conn, args.task_id, card["owner"], tenant)
        linked = linked_records(conn, card["owner"], tenant, task_id=args.task_id, before=getattr(args, "project_before", None))
        card["project_history"] = ({"status": "unavailable"} if linked is None
                                   else linked.get(args.task_id, {"entries": [], "next_before": None}))
        _print_json(card, ascii=True)
    return 0


def _cmd_check_work_sources(args):
    from hermes_cli.kanban_work_reconcile import apply, card_for_comparison, proposal
    from hermes_cli.kanban_work_sources import compare_sources, tracked_sources

    apply_id = getattr(args, "proposal", None)
    if apply_id is not None and os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Applying personal work source changes requires an operator session")
    with kbc.connect_closing() as conn:
        conn.execute("BEGIN")
        case = card_for_comparison(conn, args.task_id, args.tenant)
        sources = tracked_sources(conn, case)
    results = compare_sources(_graph_file_session(), sources, include_unchanged=True) if sources else []
    for result in results:
        result["proposal"] = proposal(case, result)
    if apply_id is not None:
        match = next((row for row in results if row["proposal"] and row["proposal"]["id"] == apply_id), None)
        if match is None:
            raise ValueError("The proposed card or source version is unavailable. Check the sources again.")
        with kbc.connect_closing() as conn:
            receipt = apply(conn, args.task_id, args.tenant, match, apply_id, args.field)
        _print_json({"task_id": args.task_id, "applied": receipt}, ascii=True)
        return 0
    _print_json({"task_id": args.task_id, "tenant": args.tenant, "sources": results}, ascii=True)
    return 0


def _cmd_update_work(args):
    from hermes_cli.kanban_commitments import update
    _worker_run_id_for(args.task_id)
    changes = _work_input()
    with kbc.connect_closing() as conn:
        _print_json(update(conn, args.task_id, changes, args.tenant), ascii=True)
    return 0


def _cmd_correct_work_source(args):
    from hermes_cli.kanban_commitments import correct_source
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Source reassignment requires an operator session")
    change = _work_input()
    with kbc.connect_closing() as conn:
        _print_json(correct_source(conn, args.task_id, change, args.tenant), ascii=True)
    return 0


def _cmd_start_document(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_document_review import start_document

    with kbc.connect_closing() as conn:
        task_id = start_document(conn, args.task_id, assignee=args.assignee, author=_profile_author())
    print(task_id)
    return 0


def _cmd_save_document(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_document_storage import save_document

    with kbc.connect_closing() as conn:
        receipt = save_document(conn, args.task_id, args.directory, project_route=args.project_route,
                                versioned=args.versioned)
    _print_json(receipt, ascii=True)
    return 0


def _cmd_record_document_draft(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_document_history import record_draft

    with kbc.connect_closing() as conn:
        _print_json(record_draft(conn, args.task_id, args.attachment_id), ascii=True)
    return 0


def _cmd_link_document_copy(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_document_copies import link_copy

    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Link a published copy in an operator session")
    tenant = _document_query_tenant(args)
    graph = _graph_file_session()
    with kbc.connect_closing() as conn:
        result = link_copy(conn, graph, args.task_id, tenant, args.saved_event, args.drive_id, args.item_id,
                           args.etag, _profile_author())
    _print_json(result, ascii=True)
    return 0


def _document_query_tenant(args):
    pinned = os.environ.get("HERMES_TENANT")
    if pinned and args.tenant is not None and args.tenant != pinned:
        raise ValueError("Use the assigned document tenant")
    return args.tenant or pinned


def _cmd_find_project_documents(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_document_library import find_documents

    with _document_board_snapshot() as conn:
        result = find_documents(conn, _document_query_tenant(args), args.customer, args.project, args.document_type,
                                args.query, args.limit)
    _print_json(result, ascii=True)
    return 0


def _cmd_document_paragraphs(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_document_findings import paragraph_page

    with _document_board_snapshot() as conn:
        page = paragraph_page(conn, args.task_id, args.attachment_id, args.start, args.limit, args.sha256, args.excerpts)
    _print_json(page, ascii=True)
    return 0


def _cmd_search_project_passages(args):
    from hermes_cli.kanban_document_search import search_body
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Search across project documents from an operator session")
    with _document_board_snapshot() as conn:
        result = search_body(conn, _document_query_tenant(args), args.customer, args.project,
                             args.document_type, args.query, args.limit, args.before)
    _print_json(result, ascii=True)
    return 0


def _cmd_cite_project_passage(args):
    from hermes_cli.kanban_document_citations import import_citation
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Attach project citations from an operator session")
    with kbc.connect_closing() as conn:
        receipt = import_citation(conn, args.task_id, _document_query_tenant(args), args.customer, args.project,
                                  args.source_task_id, args.approval_event_id, args.attachment_id, args.sha256,
                                  args.paragraph, args.excerpt, _profile_author())
    _print_json(receipt, ascii=True)
    return 0


def _cmd_prepare_project_search(args):
    from hermes_cli.kanban_document_search_index import configure
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Manage project search preparation from an operator session")
    with kbc.connect_closing() as conn:
        result = configure(conn, _document_query_tenant(args), args.customer, args.project,
                           forget=args.forget, limit=args.limit, before=args.before)
    _print_json(result, ascii=True)
    return 0


def _cmd_document_dependents(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_document_library import dependents

    with _document_board_snapshot() as conn:
        result = dependents(conn, args.task_id, _document_query_tenant(args), args.source_attachment)
    _print_json(result, ascii=True)
    return 0


def _cmd_document_status(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_document_review import document_status
    from hermes_cli.kanban_document_sources import derived_production_cards, source_impact

    directory = getattr(args, "source_directory", None)
    check_remote = getattr(args, "check_drive_sources", False)
    check_outlook = getattr(args, "check_outlook_sources", False)
    check_teams = getattr(args, "check_teams_sources", False)
    compare_remote = check_remote or check_outlook or check_teams
    check_tests = getattr(args, "check_test_sources", False)
    check_research = getattr(args, "check_research_sources", False)
    versioned = getattr(args, "versioned", False)
    save_event = getattr(args, "saved_event", None)
    saved_directory = getattr(args, "saved_directory", None)
    if save_event is not None and (saved_directory or versioned):
        raise ValueError("--saved-event already selects the exact published copy")
    if versioned and not getattr(args, "saved_directory", None):
        raise ValueError("--versioned requires --saved-directory when inspecting a published copy")
    with _document_board_snapshot() as conn:
        if getattr(args, "kanban_action", None) == "document-history":
            from hermes_cli.kanban_document_history import history
            _print_json(history(conn, args.task_id), ascii=True)
            return 0
        task = kb.get_task(conn, args.task_id)
        pinned = os.environ.get("HERMES_TENANT")
        if not task or (pinned and pinned != task.tenant):
            raise ValueError("No matching document in this tenant")
        review_event = args.review_event
        if save_event is not None:
            from hermes_cli.kanban_document_storage import receipt_review_event
            review_event = receipt_review_event(conn, args.task_id, save_event, review_event)
        status = document_status(conn, args.task_id, review_event)
        if status["handoff_integrity"] == "changed":
            _print_json(status, ascii=True)
            return 1
        readers = {}
        if check_research:
            from hermes_cli.kanban_work_research import research_source_reader
            readers["work-research"] = research_source_reader(conn, status)
        if check_tests:
            from hermes_cli.kanban_document_evidence import source_reader
            compare = source_reader(task)
            readers.update({"junit-case": compare, "junit-capture": compare})
        if directory or compare_remote or check_tests or check_research:
            derived = derived_production_cards(conn, status)
    if directory or compare_remote or check_tests or check_research:
        graph = _graph_file_session() if compare_remote else None
        if check_remote:
            graph.require_user()
            readers["microsoft-graph"] = graph.compare_source
            if status.get("linked_drive_copies"):
                from hermes_cli.kanban_document_copies import check_linked_copies
                check_linked_copies(graph, task.tenant, status["linked_drive_copies"])
        if check_outlook:
            from hermes_cli.kanban_outlook_sources import OutlookSources
            readers["outlook"] = OutlookSources(graph).compare_source
        if check_teams:
            from hermes_cli.kanban_teams_transcripts import TeamsTranscripts
            readers["teams-transcript"] = TeamsTranscripts(graph).compare_source
        status["source_impact"] = source_impact(status, directory, readers, derived)
    if save_event is not None:
        from hermes_cli.kanban_document_storage import reopen_receipt
        status["project_copy"] = reopen_receipt(status, save_event)
    elif saved_directory:
        from hermes_cli.kanban_document_storage import reopen_project_copy
        status["project_copy"] = reopen_project_copy(status, saved_directory, versioned=versioned)
    _print_json(status, ascii=True)
    requested_checks = (status[key]["status"] for key in ("source_impact", "project_copy") if key in status)
    return 0 if status["files_match"] and all(state == "match" for state in requested_checks) else 1


def _cmd_approve_completion(args: argparse.Namespace) -> int:
    from hermes_cli.adele_control import _json_object
    if sys.stdin.isatty():
        return _err("Supply the signed decision as JSON on stdin.", 2)
    data = sys.stdin.buffer.read(16385)
    if len(data) > 16384:
        return _err("Signed decision exceeds 16 KiB.", 2)
    decision = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_json_object)
    if not isinstance(decision, dict):
        return _err("Expected a signed decision object.", 2)
    with kbc.connect_closing() as conn:
        if not kb.complete_task(conn, args.task_id, signed_completion=decision):
            return _err("The card could not complete. Check its dependencies and completion contract.")
    print(f"Approved completion of {args.task_id}")
    return 0


def _cmd_complete(args: argparse.Namespace) -> int:
    """Mark one or more tasks done. Supports a single id or a list."""
    ids, rc = _require_ids(args)
    if rc:
        return rc
    summary = getattr(args, "summary", None)
    raw_meta = getattr(args, "metadata", None)
    # Handoff fields are per-run; refuse to copy them across N runs.
    if len(ids) > 1 and (summary or raw_meta):
        return _err("kanban: --summary / --metadata are per-task and can't be used "
                    "with multiple ids (would apply the same handoff to every task). "
                    "Complete tasks one at a time, or drop the flags for the bulk close.", 2)
    metadata, rc = _parse_metadata_flag(raw_meta)
    if rc:
        return rc
    fail_msg: dict[str, str] = {}
    with kbc.connect_closing() as conn:
        def op(tid):
            gate_err = _goal_gate_error(
                conn, tid, (summary or args.result or "").strip(), "completion",
                "Re-scope with kanban edit, or record the block with kanban block instead of completing.",
                "Provide evidence matching the task's acceptance criteria.")
            if gate_err:
                fail_msg[tid] = gate_err
                return False
            fail_msg[tid] = f"cannot complete {tid} (unknown id or terminal state)"
            try:
                done = kb.complete_task(conn, tid, result=args.result, summary=summary, metadata=metadata,
                                        expected_run_id=_worker_run_id_for(tid),
                                        force=bool(getattr(args, "force", False)))
            except kb.LiveClaimError:
                fail_msg[tid] = (f"cannot complete {tid}: a live worker is running it. Wait for the "
                                 f"worker, `hermes kanban reclaim {tid}` to release it, or re-run with "
                                 f"--force to close its run and complete anyway.")
                return False
            except kb.EmptyCompletionError as empty_err:
                fail_msg[tid] = (f"cannot complete {tid}: {empty_err}. Pass --result/--summary "
                                 f"describing what was done (an empty completion is not evidence).")
                return False
            if not done:
                # complete_task returns bare False for a dependency refusal too;
                # name the open parents instead of claiming the id is unknown.
                blockers = kb.unsatisfied_parents(conn, tid)
                if blockers:
                    detail = ", ".join(f"{pid} ({status})" for pid, status in blockers)
                    fail_msg[tid] = (f"cannot complete {tid}: unsatisfied parent dependencies: {detail}; "
                                     f"complete the parents first, or `hermes kanban unlink <parent> {tid}`.")
            return done

        return _bulk_apply(ids, op, lambda tid: f"Completed {tid}", fail_msg.__getitem__)


def _cmd_edit(args: argparse.Namespace) -> int:
    result = getattr(args, "result", None)
    raw_metadata = getattr(args, "metadata", None)
    summary = getattr(args, "summary", None)
    title = getattr(args, "title", None)
    body = getattr(args, "body", None)
    priority = getattr(args, "priority", None)
    if result is None and (summary is not None or raw_metadata is not None):
        return _err("kanban edit: --summary and --metadata require --result", 2)
    if all(value is None for value in (title, body, priority, result)):
        return _err("kanban edit: provide --title, --body, --priority, or --result", 2)
    metadata, rc = _parse_metadata_flag(raw_metadata)
    if rc:
        return rc
    with kbc.connect_closing() as conn:
        ok = kb.edit_task(
            conn, args.task_id, title=title, body=body, priority=priority,
            result=result, summary=summary, metadata=metadata,
        )
    return _ok_or_err(
        ok,
        f"cannot edit {args.task_id} (unknown id, or --result used on a task that is not done)",
        f"Edited {args.task_id}",
    )


def _commented(conn, reason: Optional[str], author, prefix: str, op):
    """Wrap a per-task ``op`` so a ``reason`` is first recorded as a ``PREFIX: reason`` comment."""
    def run(tid):
        if reason:
            kb.add_comment(conn, tid, author, f"{prefix}: {reason}")
        return op(tid)
    return run


def _cmd_block(args: argparse.Namespace) -> int:
    reason = _joined_words(args.reason)
    kind = getattr(args, "kind", None)
    author = _profile_author()
    ids = _bulk_ids(args)
    suffix = f": {reason}" if reason else ""
    with kbc.connect_closing() as conn:
        def ok_msg(tid):
            # Report where it landed: dependency blocks -> todo, tripped unblock-loop breaker -> triage.
            landed = kb.get_task(conn, tid)
            where = landed.status if landed else "blocked"
            if where == "todo":
                return f"{tid} → todo (dependency wait){suffix}"
            if kind == "dependency" and where == "blocked":
                return f"Blocked {tid} as needs_input (no open parent to wait on){suffix}"
            if where == "triage":
                # Only a typed owner-input block carries a question for a human.
                verdict = ("needs a human decision" if (landed.block_kind if landed else kind) == "needs_input"
                           else "orchestration attention needed")
                return f"{tid} → triage (unblock loop detected — {verdict}){suffix}"
            return f"Blocked {tid}{suffix}"

        op = _commented(conn, reason, author, "BLOCKED", lambda tid: kb.block_task(
            conn, tid, reason=reason, kind=kind, expected_run_id=_worker_run_id_for(tid)))
        return _bulk_apply(ids, op, ok_msg, lambda tid: f"cannot block {tid}")


def _cmd_schedule(args: argparse.Namespace) -> int:
    reason = _joined_words(args.reason)
    author = _profile_author()
    ids = _bulk_ids(args)
    suffix = f": {reason}" if reason else ""
    with kbc.connect_closing() as conn:
        op = _commented(conn, reason, author, "SCHEDULED", lambda tid: kb.schedule_task(
            conn, tid, reason=reason, expected_run_id=_worker_run_id_for(tid)))
        return _bulk_apply(ids, op, lambda tid: f"Scheduled {tid}{suffix}", lambda tid: f"cannot schedule {tid}")


def _cmd_unblock(args: argparse.Namespace) -> int:
    if os.environ.get("HERMES_KANBAN_TASK"):
        return _err("kanban unblock is orchestrator-only; workers must hand off their assigned task")
    ids, rc = _require_ids(args)
    if rc:
        return rc
    reason = _stripped_or_none(getattr(args, "reason", None))
    author = _profile_author() if reason else None
    suffix = f": {reason}" if reason else ""
    with kbc.connect_closing() as conn:
        op = _commented(conn, reason, author, "UNBLOCK", lambda tid: kb.unblock_task(conn, tid))
        return _bulk_apply(ids, op, lambda tid: f"Unblocked {tid}{suffix}",
                           lambda tid: f"cannot unblock {tid} (not blocked/scheduled?)")


def _cmd_return_manual_work(args: argparse.Namespace) -> int:
    from hermes_cli.adele_control import valid_status_request_id
    from hermes_cli.kanban_run_cancel import return_manual_work

    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Return manual work from the operator session")
    pinned = os.environ.get("HERMES_TENANT")
    if pinned and args.tenant and pinned != args.tenant:
        raise ValueError("Use the assigned tenant")
    if not valid_status_request_id(args.cancel_request):
        raise ValueError("Use the original cancellation request ID")
    with kbc.connect_closing() as conn:
        result = return_manual_work(conn, board=kb.get_current_board(), tenant=args.tenant or pinned,
                                    task_id=args.task_id, request_id=args.cancel_request, summary=args.summary)
    _print_json(result, ascii=True)
    return 0


def _cmd_request_review(args: argparse.Namespace) -> int:
    tid = args.task_id
    summary = _stripped_or_none(getattr(args, "summary", None))
    metadata, rc = _parse_metadata_flag(getattr(args, "metadata", None))
    if rc:
        return rc
    with kbc.connect_closing() as conn:
        gate_err = _goal_gate_error(
            conn, tid, summary or "", "review handoff",
            "Record the block with kanban block instead of requesting review.",
            "Provide acceptance evidence matching the task.")
        if gate_err:
            return _err(gate_err)
        ok, reason = kb.request_review(
            conn, tid, summary=summary, metadata=metadata, reviewer=getattr(args, "reviewer", None),
            expected_run_id=_worker_run_id_for(tid), force=bool(getattr(args, "force", False)), with_reason=True)
        if not ok:
            return _err(f"cannot request review for {tid}: {reason or 'not running/ready?'}")
        persisted_run = kb.latest_run(conn, tid)
        display_summary = persisted_run.summary if persisted_run else None
        print(f"Requested review for {tid}" + (f": {display_summary}" if display_summary else ""))
    return 0


def _cmd_request_changes(args: argparse.Namespace) -> int:
    tid = args.task_id
    reason = " ".join(args.reason).strip()
    with kbc.connect_closing() as conn:
        ok, detail = kb.request_changes(conn, tid, reason=reason, expected_run_id=_worker_run_id_for(tid))
        if not ok:
            return _err(f"cannot request changes for {tid}: {detail or 'invalid review state'}")
        print(f"Requested changes for {tid}" + (f"; routed to {detail}" if detail else ""))
    return 0


def _cmd_reopen_review(args: argparse.Namespace) -> int:
    ids, rc = _require_ids(args)
    if rc:
        return rc
    reason = getattr(args, "reason", None)
    if reason is not None:
        reason = str(kb.redact_review_value(reason.strip())).strip() or None
    author = _profile_author() if reason else None
    suffix = f": {reason}" if reason else ""
    with kbc.connect_closing() as conn:
        def op(tid):
            if not kb.reopen_review_task(conn, tid):
                return False
            if reason:
                kb.add_comment(conn, tid, author or "operator", f"CHANGES REQUESTED: {reason}")
            return True

        return _bulk_apply(ids, op, lambda tid: f"Reopened {tid}{suffix}",
                           lambda tid: f"cannot reopen {tid} (not in review?)")


def _cmd_promote(args: argparse.Namespace) -> int:
    reason = _joined_words(args.reason)
    author = _profile_author()
    # Dedupe while preserving order; positional task_id always first.
    ids = list(dict.fromkeys(_bulk_ids(args)))
    dry_run = bool(args.dry_run)

    results: list[dict[str, object]] = []
    with kbc.connect_closing() as conn:
        for tid in ids:
            ok, err = kb.promote_task(conn, tid, actor=author, reason=reason, dry_run=dry_run)
            results.append({"task_id": tid, "promoted": ok, "dry_run": dry_run,
                            "reason": reason, "error": err})

    failed = [r for r in results if not r["promoted"]]
    if getattr(args, "json", False):
        # Single-id stays a flat object for back-compat; bulk emits a list.
        _print_json(results[0] if len(results) == 1 else results)
        return 0 if not failed else 1

    tag = " (dry)" if dry_run else ""
    label = "Would promote" if dry_run else "Promoted"
    suffix = f": {reason}" if reason else ""
    for r in results:
        if r["promoted"]:
            print(f"{label} {r['task_id']} -> ready{tag}{suffix}")
        else:
            print(f"cannot promote {r['task_id']}: {r['error']}", file=sys.stderr)
    return 0 if not failed else 1


def _cmd_archive(args: argparse.Namespace) -> int:
    ids = list(args.task_ids or [])
    purge_ids = list(getattr(args, "purge_ids", None) or [])
    if ids and purge_ids:
        return _err("choose either task_ids to archive or --rm archived task_ids")
    if not ids and not purge_ids:
        return _err("at least one task_id is required")
    with kbc.connect_closing() as conn:
        if purge_ids:
            return _bulk_apply(purge_ids, lambda tid: kb.delete_archived_task(conn, tid), lambda tid: f"Deleted {tid}",
                               lambda tid: f"cannot delete {tid} (must already be archived)")
        return _bulk_apply(ids, lambda tid: kb.archive_task(conn, tid),
                           lambda tid: f"Archived {tid}", lambda tid: f"cannot archive {tid}")


def _cmd_stats(args: argparse.Namespace) -> int:
    with kbc.connect_closing() as conn:
        stats = kb.board_stats(conn)
    if _json_out(args, stats):
        return 0
    print("By status:")
    for k in kanban_workflow.DEFAULT_WORKFLOW.keys():
        print(f"  {k:8s}  {stats['by_status'].get(k, 0)}")
    if stats["by_assignee"]:
        print("\nBy assignee:")
        for who, counts in sorted(stats["by_assignee"].items()):
            print(f"  {who:20s}  {_fmt_counts(counts)}")
    age = stats["oldest_ready_age_seconds"]
    if age is not None:
        print(f"\nOldest ready task age: {int(age)}s")
    return 0


def _caller_identity_for_target(platform: str, chat_id: str, thread_id, user_id, user_id_alt) -> tuple:
    """``(user_id, user_id_alt)`` for a subscription, the calling gateway session's sender filled
    in when the target IS that session's chat and no id was given. An agent running this command
    from a group chat omits ``--user-id``; under ``group_sessions_per_user`` the wake would then key
    a second, participant-less session (#147522). Another chat's (or topic's) subscription is
    never stamped with the caller's identity."""
    if user_id or user_id_alt:  # an explicit recipient is never paired with the caller's other id
        return user_id, user_id_alt
    from gateway.session_context import get_session_env
    if (str(get_session_env("HERMES_SESSION_PLATFORM", "")).lower() != str(platform or "").lower()
            or str(get_session_env("HERMES_SESSION_CHAT_ID", "")) != str(chat_id or "")
            or str(get_session_env("HERMES_SESSION_THREAD_ID", "")) != str(thread_id or "")):
        return user_id, user_id_alt
    return (get_session_env("HERMES_SESSION_USER_ID", "") or None,
            get_session_env("HERMES_SESSION_USER_ID_ALT", "") or None)


def _cmd_notify_subscribe(args: argparse.Namespace) -> int:
    delivery_metadata = {
        key: value
        for key, value in (
            ("parent_chat_id", getattr(args, "parent_chat_id", None)),
            ("guild_id", getattr(args, "guild_id", None)),
        )
        if value
    }
    from hermes_cli.kanban_notify_thread import resolve_subscribe_thread
    with kbc.connect_closing() as conn:
        if kb.get_task(conn, args.task_id) is None:
            return _err(f"no such task: {args.task_id}")
        thread_id = resolve_subscribe_thread(conn, args)
        user_id, user_id_alt = _caller_identity_for_target(
            args.platform, args.chat_id, thread_id, args.user_id, getattr(args, "user_id_alt", None))
        kbn.add_notify_sub(
            conn, task_id=args.task_id, platform=args.platform, chat_id=args.chat_id,
            chat_type=args.chat_type, thread_id=thread_id, user_id=user_id,
            user_id_alt=user_id_alt,
            notifier_profile=args.notifier_profile or _profile_author(),
            delivery_mode=getattr(args, "delivery_mode", None),
            delivery_metadata=delivery_metadata or None,
        )
    print(f"Subscribed {args.platform}:{args.chat_id}" + (f":{thread_id}" if thread_id else "") + f" to {args.task_id}")
    return 0


def _cmd_notify_list(args: argparse.Namespace) -> int:
    with kbc.connect_closing() as conn:
        subs = kbn.list_notify_subs(conn, args.task_id)
    if _json_out(args, subs):
        return 0
    if not subs:
        print("(no subscriptions)")
        return 0
    for s in subs:
        thr = f":{s['thread_id']}" if s.get("thread_id") else ""
        dmode, ctype = s.get("delivery_mode") or "notify", s.get("chat_type") or "dm"
        extras = "".join((
            f"  owner={s['notifier_profile']}" if s.get("notifier_profile") else "",
            "" if ctype == "dm" else f"  chat_type={ctype}",
            f"  user_id_alt={s['user_id_alt']}" if s.get("user_id_alt") else "",
            "" if dmode == "notify" else f"  mode={dmode}",
        ))
        print(f"  {s['task_id']:10s}  {s['platform']}:{s['chat_id']}{thr}  (since event {s['last_event_id']}){extras}")
    return 0


def _cmd_notify_unsubscribe(args: argparse.Namespace) -> int:
    from hermes_cli.kanban_notify_thread import resolve_unsubscribe_thread
    with kbc.connect_closing() as conn:
        ok = kbn.remove_notify_sub(conn, task_id=args.task_id, platform=args.platform, chat_id=args.chat_id,
                                  thread_id=resolve_unsubscribe_thread(conn, args))
    return _ok_or_err(ok, "(no such subscription)", f"Unsubscribed from {args.task_id}")


def _cmd_log(args: argparse.Namespace) -> int:
    content = kb.read_worker_log(args.task_id, tail_bytes=args.tail)
    if content is None:
        return _err(f"(no log for {args.task_id} — task may not have spawned yet)")
    sys.stdout.write(content)
    if not content.endswith("\n"):
        sys.stdout.write("\n")
    return 0


def _cmd_runs(args: argparse.Namespace) -> int:
    """Show attempt history for a task."""
    rsk, rc = _run_state_kwargs(args, "runs")
    if rc:
        return rc
    with kbc.connect_closing() as conn:
        runs = kb.list_runs(conn, args.task_id, **rsk)
    if _json_out(args, [_obj_dict(r, _RUNS_RUN_FIELDS) for r in runs]):
        return 0
    if not runs:
        print(f"(no runs yet for {args.task_id})")
        return 0
    print(f"{'#':3s}  {'OUTCOME':12s}  {'WORK STATE':16s}  {'PROFILE':16s}  {'ELAPSED':>8s}  STARTED")
    for i, r in enumerate(runs, 1):
        end = r.ended_at or int(time.time())
        # Clamp to 0 so NTP backward-jumps don't print negative durations.
        elapsed = max(0, end - r.started_at)
        el = f"{elapsed}s" if elapsed < 60 else f"{elapsed // 60}m" if elapsed < 3600 else f"{elapsed / 3600:.1f}h"
        outcome = r.outcome or ("(running)" if not r.ended_at else r.status)
        print(f"{i:3d}  {outcome:12s}  {r.work_state:16s}  {(r.profile or '-'):16s}  {el:>8s}  {_fmt_ts(r.started_at)}")
        if r.summary:
            print(f"     → {r.summary.splitlines()[0][:100]}")
        if r.error:
            print(f"     ✖ {r.error[:100]}")
    return 0


def _cmd_context(args: argparse.Namespace) -> int:
    with kbc.connect_closing() as conn:
        text = kb.build_worker_context(conn, args.task_id)
    print(text)
    return 0


def _run_triage_sweep(args: argparse.Namespace, verb: str, mod, run_one, json_key: str,
                      json_fields: tuple[str, ...], human_ok) -> int:
    """Shared driver for ``specify`` / ``decompose``: validate ids (one task id XOR ``--all``), run
    ``run_one(tid, author=...)`` per id, print JSON or human lines, exit code."""
    all_flag = bool(getattr(args, "all_triage", False))
    author = getattr(args, "author", None) or _profile_author()
    want_json = bool(getattr(args, "json", False))
    tenant = getattr(args, "tenant", None)
    if args.task_id and all_flag:
        return _err("kanban: pass either a task id OR --all, not both", 2)
    if all_flag:
        ids = mod.list_triage_ids(tenant=tenant)
        if not ids:
            if want_json:
                print(json.dumps({json_key: 0, "total": 0}))
            else:
                print("No triage tasks" + (f" for tenant {tenant!r}" if tenant else "") + ".")
            return 0
    elif args.task_id:
        ids = [args.task_id]
    else:
        return _err(f"kanban: {verb} requires a task id or --all", 2)

    ok_count = 0
    for tid in ids:
        outcome = run_one(tid, author=author)
        if outcome.ok:
            ok_count += 1
        if want_json:
            print(json.dumps(_obj_dict(outcome, json_fields)))
        elif outcome.ok:
            print(human_ok(outcome))
        else:
            print(f"kanban: {verb} {outcome.task_id}: {outcome.reason}", file=sys.stderr)
    if not all_flag:
        return 0 if ok_count == 1 else 1
    # --all: exit 1 only when every candidate failed (honest signal for scripts).
    return 0 if (ok_count > 0 or not ids) else 1


def _retitled_suffix(outcome) -> str:
    return f" — retitled: {outcome.new_title!r}" if outcome.new_title else ""


def _cmd_specify(args: argparse.Namespace) -> int:
    """Spec a triage task (or all) via the auxiliary LLM, promote to todo."""
    from hermes_cli import kanban_specify as spec

    return _run_triage_sweep(args, "specify", spec, spec.specify_task, "specified",
                             ("task_id", "ok", "reason", "new_title"),
                             lambda o: f"Specified {o.task_id} → todo{_retitled_suffix(o)}")


def _decompose_ok_line(o) -> str:
    if o.fanout and o.child_ids:
        return (f"Decomposed {o.task_id} → {len(o.child_ids)} "
                f"children ({', '.join(o.child_ids)}); root promoted to todo")
    return f"Specified {o.task_id} → todo (no fanout){_retitled_suffix(o)}"


def _cmd_routing_status(args):
    from hermes_cli.kanban_db_graph import routing_status
    if os.environ.get("HERMES_KANBAN_TASK"):
        raise ValueError("Inspect graph assignments from the operator session")
    with kbc.connect_closing() as conn:
        conn.execute("BEGIN")
        _print_json(routing_status(conn, args.task_id, _document_query_tenant(args)), ascii=True)
    return 0


def _cmd_decompose(args: argparse.Namespace) -> int:
    """Fan a triage task (or all) out into child tasks via the auxiliary LLM."""
    from hermes_cli import kanban_decompose as decomp

    return _run_triage_sweep(args, "decompose", decomp, decomp.decompose_task, "decomposed",
                             ("task_id", "ok", "reason", "fanout", "child_ids", "new_title"), _decompose_ok_line)


_HANDLERS = {
    "init": _cmd_init, "create": _cmd_create, "swarm": _cmd_swarm,
    "list": _cmd_list, "ls": _cmd_list, "show": _cmd_show,
    "assign": _cmd_assign, "set-model": _cmd_set_model,
    "reclaim": _cmd_reclaim, "reassign": _cmd_reassign,
    "diagnostics": _cmd_diagnostics, "diag": _cmd_diagnostics,
    "link": _cmd_link, "unlink": _cmd_unlink, "claim": _cmd_claim,
    "comment": _cmd_comment, "attach": _cmd_attach,
    "attachments": _cmd_attachments, "attach-rm": _cmd_attach_rm,
    "complete": _cmd_complete, "edit": _cmd_edit, "block": _cmd_block,
    "completion-review": _cmd_completion_review, "approve-completion": _cmd_approve_completion,
    "document-status": _cmd_document_status,
    "document-paragraphs": _cmd_document_paragraphs,
    "document-history": _cmd_document_status,
    "find-project-documents": _cmd_find_project_documents,
    "search-project-passages": _cmd_search_project_passages,
    "cite-project-passage": _cmd_cite_project_passage,
    "prepare-project-search": _cmd_prepare_project_search,
    "inspect-project-pr": _cmd_project_history,
    "record-project-entry": _cmd_project_history,
    "link-work-project-entry": _cmd_project_history,
    "project-history": _cmd_project_history,
    "document-dependents": _cmd_document_dependents,
    "link-document-copy": _cmd_link_document_copy,
    "record-document-draft": _cmd_record_document_draft,
    "start-document": _cmd_start_document,
    "find-document-sources": _cmd_find_document_sources,
    "import-document-source": _cmd_import_document_source,
    "import-test-evidence": _cmd_import_test_evidence,
    "find-drive-sources": _cmd_find_drive_sources,
    "import-drive-source": _cmd_import_drive_source,
    "find-outlook-mail": _cmd_find_outlook_mail,
    "review-outlook-work": _cmd_review_outlook_work,
    "review-personal-mail": _cmd_personal_mail,
    "personal-mail-drafts": _cmd_personal_mail,
    "inspect-outlook-work": _cmd_inspect_outlook_work,
    "track-outlook-work": _cmd_track_outlook_work,
    "todo-lists": _cmd_todo_lists,
    "todo-tasks": _cmd_todo_tasks,
    "planner-tasks": _cmd_planner_tasks,
    "track-planner": _cmd_track_planner,
    "track-todo": _cmd_track_todo,
    "find-outlook-meetings": _cmd_find_outlook_meetings,
    "review-teams-work": _cmd_review_teams_work,
    "find-meeting-times": _cmd_meeting_times,
    "meeting-candidates": _cmd_meeting_times,
    "find-teams-transcripts": _cmd_find_teams_transcripts,
    "import-teams-transcript": _cmd_import_teams_transcript,
    "import-outlook-source": _cmd_import_outlook_source,
    "track-work": _cmd_track_work,
    "work-brief": _cmd_work_brief,
    "prepare-work-document": _cmd_prepare_work_document,
    "work-attention": _cmd_work_attention,
    "work-presence": _cmd_work_attention,
    "work-feedback": _cmd_work_attention,
    "work-attention-report": _cmd_work_attention,
    "work-attention-calendar": _cmd_work_attention,
    "work-plan": _cmd_work_plan,
    "work-plan-preferences": _cmd_work_plan_preferences,
    "work-detail": _cmd_work_detail,
    "check-work-sources": _cmd_check_work_sources,
    "apply-work-source": _cmd_check_work_sources,
    "support-log": _cmd_support_log,
    "review-support-inquiry": _cmd_review_support_inquiry,
    "support-hypotheses": _cmd_support_hypotheses,
    "review-support-hypothesis": _cmd_support_hypotheses,
    "support-information": _cmd_support_information,
    "ask-support-information": _cmd_support_information,
    "mark-support-question-delivered": _cmd_support_information,
    "receive-support-information": _cmd_support_information,
    "resume-support-information": _cmd_support_information,
    "find-learn-docs": _cmd_find_learn_docs,
    "refresh-work-research": _cmd_work_research,
    "attach-work-research": _cmd_work_research,
    "service-health-issues": _cmd_service_health_issues,
    "attach-service-health": _cmd_attach_service_health,
    "check-service-health": _cmd_check_service_health,
    "inspect-learn-doc": _cmd_inspect_learn_doc,
    "check-learn-evidence": _cmd_check_learn_evidence,
    "review-learn-evidence": _cmd_review_learn_evidence,
    "attach-learn-evidence": _cmd_attach_learn_evidence,
    "support-status": _cmd_support_status,
    "support-brief": _cmd_support_brief,
    "support-estimate": _cmd_support_estimate,
    "support-crm-review": _cmd_crm_correction,
    "correct-support-crm": _cmd_crm_correction,
    "support-sync-replies": _cmd_support_sync_replies,
    "support-crm-deliver": _cmd_support_crm_deliver,
    "update-work": _cmd_update_work,
    "correct-work-source": _cmd_correct_work_source,
    "save-document": _cmd_save_document,
    "schedule": _cmd_schedule, "unblock": _cmd_unblock,
    "return-manual-work": _cmd_return_manual_work,
    "request-review": _cmd_request_review, "request-changes": _cmd_request_changes,
    "reopen-review": _cmd_reopen_review, "promote": _cmd_promote,
    "archive": _cmd_archive, "tail": _cmd_tail, "dispatch": _cmd_dispatch,
    "daemon": _cmd_daemon, "watch": _cmd_watch, "stats": _cmd_stats,
    "log": _cmd_log, "runs": _cmd_runs, "heartbeat": _cmd_heartbeat,
    "assignees": _cmd_assignees, "notify-subscribe": _cmd_notify_subscribe,
    "notify-list": _cmd_notify_list, "notify-unsubscribe": _cmd_notify_unsubscribe,
    "context": _cmd_context, "specify": _cmd_specify, "decompose": _cmd_decompose,
    "routing-status": _cmd_routing_status,
    "gc": _cmd_gc,
}


# --- Slash-command entry point (used by /kanban from CLI and gateway) ---

_SLASH_KANBAN_HELP = """\
**/kanban** — manage the shared task board.

Common subcommands:
  `list` (alias `ls`)   List tasks on the current board
  `show <id>`           Task details + comments + events
  `stats`               Per-status / per-assignee counts
  `create <title>…`     Create a task (auto-subscribes you to events)
  `comment <id> <msg>`  Append a comment
  `attach <id> <path>`  Attach a local file; `attachments <id>` to list
  `complete <id>…`      Mark task(s) done
  `request-review <id>` Enter first-class review; `request-changes <id> <reason>` returns an active review to its implementer
  `block <id> [reason]` Mark blocked; `schedule <id> [reason]` parks time-delay work; `unblock <id>` to revive
  `assign <id> <profile>`  Reassign
  `boards list`         Show all boards
  `assignees`           Known profiles + counts
  `context <id>`        Full worker-context dump
  `runs <id>`           Attempt history
  `log <id>`            Worker log

Use `/kanban review-outlook-work mail` or `meeting` for local Outlook review instructions.
Use `/kanban personal-mail-drafts TASK_ID --tenant TENANT` to read local reply drafts.
Use `/kanban review-teams-work -h` for personal commitments from a meeting transcript.
Use `/kanban find-meeting-times --tenant TENANT` to coordinate required participants' calendars.
Run `/kanban <subcommand> -h` for arguments. \
Read-only commands are safe while an agent is running.\
"""


def run_slash(rest: str) -> str:
    """Execute a ``/kanban …`` string (``rest`` = everything after ``/kanban``) and return captured
    stdout/stderr. Shared by the interactive CLI and the gateway so formatting is identical."""
    import io

    # Non-posix split (Windows) keeps backslashes as path separators but
    # leaves quote characters in the tokens — strip a fully wrapping pair
    # so `"my task"` reaches argparse as `my task`, not `"my task"`.
    tokens = []
    if rest and rest.strip():
        for tok in shlex.split(rest, posix=os.name == "posix"):
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
                tok = tok[1:-1]
            tokens.append(tok)

    # Bare ``/kanban`` or ``/kanban help`` / ``--help`` / ``-h`` / ``?``:
    # show the curated short-help block instead of dumping argparse's full
    # usage tree (which is enormous and reads as garbage in a chat
    # bubble).  Per-subcommand help still works via ``/kanban foo -h``.
    if not tokens or tokens[0] in {"help", "--help", "-h", "?"}:
        return _SLASH_KANBAN_HELP
    # build_parser() needs a subparsers action to attach to: build a throwaway one and drive
    # kanban_parser directly so usage/error text reads ``/kanban``.
    _wrap = argparse.ArgumentParser(prog="/kanban-wrap", add_help=False)
    _wrap.exit_on_error = False  # type: ignore[attr-defined]
    kanban_parser = build_parser(_wrap.add_subparsers(dest="_top"))
    kanban_parser.prog = "/kanban"
    kanban_parser.exit_on_error = False  # type: ignore[attr-defined]
    subparsers = [a for a in kanban_parser._actions if isinstance(a, argparse._SubParsersAction)]
    for _action in subparsers:
        for _name, _choice in _action.choices.items():
            _choice.prog = f"/kanban {_name}"
            _choice.exit_on_error = False  # type: ignore[attr-defined]

    def _usage_for_error() -> str:
        if tokens:
            for _action in subparsers:
                subparser = _action.choices.get(tokens[0])
                if subparser is not None:
                    return subparser.format_usage().rstrip()
        return kanban_parser.format_usage().rstrip()

    buf_out, buf_err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            args = kanban_parser.parse_args(tokens)
    except SystemExit as exc:
        out, err = buf_out.getvalue().rstrip(), buf_err.getvalue().rstrip()
        if exc.code in {0, None} and out:  # ``-h`` help dump
            return out
        body = err or out
        return f"⚠ /kanban usage error\n{body}" if body else "⚠ /kanban usage error"
    except argparse.ArgumentError as exc:
        return f"⚠ /kanban usage error\n{_usage_for_error()}\n{exc}"

    if getattr(args, "kanban_action", None) in {"completion-review", "approve-completion"}:
        return "Open the operator review in a local terminal with hermes kanban."

    if getattr(args, "kanban_action", None) == "work-plan" and not args.saved_calendar:
        return ("채팅에서는 /kanban work-plan START END --saved-calendar로 계획용으로 공유한 일정을 사용하세요. "
                "실시간 Outlook 일정은 로컬 터미널의 hermes kanban work-plan에서 조회할 수 있습니다.")
    if getattr(args, "kanban_action", None) == "work-attention-calendar" and not args.clear:
        return "로컬 터미널에서 Outlook 토큰을 hermes kanban work-attention-calendar --until END에 전달하세요. 계획에도 공유하려면 --for-planning을 추가하세요."

    if getattr(args, "kanban_action", None) == "correct-support-crm":
        return "Review the case with /kanban support-crm-review TASK_ID. Pipe the selected correction JSON into hermes kanban correct-support-crm TASK_ID in your terminal."

    if getattr(args, "kanban_action", None) == "review-support-inquiry":
        return ("연결된 고객 메일은 로컬 터미널에서 검토하세요. 로그인된 Azure CLI 예시:\n"
                "az account get-access-token --resource-type ms-graph --query accessToken -o tsv "
                "| hermes kanban review-support-inquiry TASK_ID MAILBOX_ID ITEM_ID --change-key CHANGE_KEY --tenant TENANT\n"
                "접수 결과는 /kanban support-brief TASK_ID --tenant TENANT에서 확인하세요.")

    if getattr(args, "kanban_action", None) == "inspect-project-pr":
        return ("Inspect the selected checkout from its local terminal: hermes kanban inspect-project-pr "
                "CUSTOMER PROJECT --tenant TENANT --workspace . --pull-request PR_URL")
    if getattr(args, "kanban_action", None) == "record-project-entry":
        return ("Pipe the entry JSON into hermes kanban record-project-entry CUSTOMER PROJECT --tenant TENANT in a local terminal. "
                "To attach a reviewed PR, include --workspace PATH --pull-request PR_URL --pr-revision REV.")

    if getattr(args, "kanban_action", None) in {"service-health-issues", "attach-service-health", "check-service-health"}:
        commands = {
            "service-health-issues": "service-health-issues ORGANIZATION_ID"
                                   + (" --issue-id ISSUE_ID" if getattr(args, "issue_id", None) is not None else ""),
            "attach-service-health": "attach-service-health TASK_ID ORGANIZATION_ID USER_ID ISSUE_ID --revision REV --tenant TENANT",
            "check-service-health": "check-service-health TASK_ID --tenant TENANT",
        }
        return ("M365 서비스 공지는 로컬 터미널에서 조회하세요. 선택한 조직에 권한이 있는 위임 Graph 토큰을 "
                f"hermes kanban {commands[args.kanban_action]} 명령의 표준 입력으로 전달하세요. "
                "토큰을 채팅에 입력하지 마세요.")

    if getattr(args, "kanban_action", None) == "find-meeting-times":
        return ("로컬 터미널에서 근무시간과 참여자를 선택하세요. 로그인된 Azure CLI 예시:\n"
                "az account get-access-token --resource-type ms-graph --query accessToken -o tsv "
                "| hermes kanban find-meeting-times --tenant TENANT\n"
                "업무 카드에서 다시 보려면 --share-with-task TASK_ID를 추가하고 기록을 확인한 뒤 "
                "/kanban meeting-candidates TASK_ID --tenant TENANT를 사용하세요.")

    if getattr(args, "kanban_action", None) == "review-teams-work":
        return ("Teams 회의 약속은 로컬 터미널에서 검토하세요. 로그인된 Azure CLI 예시:\n"
                "az account get-access-token --resource-type ms-graph --query accessToken -o tsv "
                "| hermes kanban review-teams-work USER_ID MEETING_ID TRANSCRIPT_ID --tenant TENANT")

    if getattr(args, "kanban_action", None) == "review-personal-mail":
        return ("개인 메일은 로컬 터미널에서 검토하세요. 로그인된 Azure CLI 예시:\n"
                "az account get-access-token --resource-type ms-graph --query accessToken -o tsv "
                "| hermes kanban review-personal-mail MAILBOX_ID ITEM_ID --change-key CHANGE_KEY --tenant TENANT\n"
                "저장한 초안은 /kanban personal-mail-drafts TASK_ID --tenant TENANT에서 확인하세요.")

    if getattr(args, "kanban_action", None) in {"review-outlook-work", "inspect-outlook-work", "track-outlook-work"}:
        return ("Outlook 약속은 로컬 터미널에서 검토하세요. 로그인된 Azure CLI에서 다음 명령을 사용하세요.\n"
                "az account get-access-token --resource-type ms-graph --query accessToken -o tsv "
                f"| hermes kanban review-outlook-work {args.kind}\n"
                "조직별 보드는 로컬 명령에 --tenant TENANT를, 보드 선택은 kanban 뒤에 --board BOARD를 추가하세요.")

    with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        try:
            kanban_command(args)
        except SystemExit:
            pass
        except Exception as exc:
            print(f"error: {exc}", file=sys.stderr)

    out, err = buf_out.getvalue().rstrip(), buf_err.getvalue().rstrip()
    if err and out:
        return f"{out}\n{err}"
    return err if err else (out or "(no output)")
