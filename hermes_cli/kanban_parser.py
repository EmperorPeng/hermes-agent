"""Argparse tree for ``hermes kanban …`` (``build_parser``).

The subcommand tree is declared as data — one ``_cmd(...)`` record per
subcommand holding its ``add_parser`` kwargs and an ordered tuple of
``add_argument`` specs — and materialised by ``_add_commands``. Order of
records and arguments is the order argparse renders in ``--help``.
"""

from __future__ import annotations

import argparse

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_notify as kbn


def _arg(*flags: str, **kw):
    return (flags, kw)


def _cmd(name: str, args=(), *, children=None, **parser_kw):
    """``children`` = ``(dest, [specs])`` for a nested subparser group."""
    return (name, parser_kw, tuple(args), children)


def _add_commands(sub: argparse._SubParsersAction, specs) -> None:
    for name, parser_kw, args, children in specs:
        p = sub.add_parser(name, **parser_kw)
        for flags, kw in args:
            p.add_argument(*flags, **kw)
        if children:
            dest, child_specs = children
            _add_commands(p.add_subparsers(dest=dest), child_specs)


def _json_flag(**kw):
    return _arg("--json", action="store_true", **kw)


def _reason(help: str):
    return _arg("--reason", help=help)


def _nonnegative_int(value: str) -> int:
    """argparse type for retention days: a negative window builds a future cutoff
    that matches every row, so reject it at the CLI boundary before any sweep."""
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("retention days must be >= 0 (0 disables that sweep)")
    return parsed


def _run_state_args(type_help: str):
    return (
        _arg("--state-type", choices=("status", "outcome"), help=f"With --state-name: {type_help}"),
        _arg("--state-name", metavar="VALUE",
             help="With --state-type: keep runs whose column equals this value"),
    )


def _triage_sweep_args(verb: str, Verb: str, noun: str):
    """Shared ``specify`` / ``decompose`` arguments."""
    return (
        _arg("task_id", nargs="?", help=f"Task id to {verb} (required unless --all is given)"),
        _arg("--all", dest="all_triage", action="store_true", help=f"{Verb} every task currently in the triage column"),
        _arg("--tenant", help="When used with --all, restrict the sweep to this tenant"),
        _arg("--author",
             help=f"Author name recorded on the audit comment (default: $HERMES_PROFILE or '{noun}')"),
        _json_flag(help="Emit one JSON object per task on stdout"),
    )


def _bulk_ids(verb: str):
    return _arg("--ids", nargs="+", help=f"Additional task ids to {verb} with the same reason (bulk mode)")


_TASK_ID = _arg("task_id")
_TASK_IDS = _arg("task_ids", nargs="+")
_SLUG = _arg("slug")
_TENANT = _arg("--tenant", help="Tenant namespace")
_OUTLOOK_WORK = (_arg("kind", choices=("mail", "meeting")), _arg("mailbox_id"), _arg("item_id"),
                 _arg("--change-key", required=True, help="Exact changeKey from the selected Outlook result"), _TENANT)
_TRACK_EXTERNAL = (
    _arg("--revision", required=True, help="Exact revision returned by the selected task listing"),
    _arg("--disposition", required=True, choices=("mine", "unclear", "mention", "other-owner")),
    _arg("--category", default="routine", choices=("routine", "customer", "important-project")),
    _arg("--task-id", help="Link the selected source to this existing personal commitment"),
    _TENANT,
)
_PRIORITY = _arg("--priority", type=int, default=0, help="Priority tiebreaker")
_RECLAIM_REASON = _reason("Human-readable reason (recorded on the reclaimed event)")
_NOTIFY_TARGET = (
    _arg("--platform", required=True),
    _arg("--chat-id", required=True),
    _arg("--thread-id"),
)
_STEP_HANDOFF = (
    _arg("--summary", help="Structured handoff summary. Falls back to --result if omitted."),
    _arg("--metadata", help="JSON dict of structured facts to store on the latest completed run."),
)

_BOARD_SPECS = [
    _cmd("list", [
        _json_flag(),
        _arg("--all", action="store_true", help="Include archived boards too"),
    ], aliases=["ls"], help="List all boards with task counts"),
    _cmd("create", [
        _arg("slug", help="Board slug (kebab-case, e.g. atm10-server)"),
        _arg("--name", help="Human-readable display name (defaults to Title Case of slug)"),
        _arg("--description", help="Optional description"),
        _arg("--icon", help="Optional emoji or single-character icon for the dashboard"),
        _arg("--color", help="Optional hex color (e.g. '#8b5cf6') for the dashboard"),
        _arg("--switch", action="store_true", help="Switch to the new board after creating it"),
        _arg("--default-workdir", help="Default workspace path for tasks created on this board"),
    ], aliases=["new"], help="Create a new board"),
    _cmd("rm", [
        _SLUG,
        _arg("--delete", action="store_true",
             help="Hard-delete the board directory instead of archiving it. "
                  "Default is to move it to boards/_archived/ so it's recoverable."),
    ], aliases=["remove", "delete"], help="Archive (default) or delete a board"),
    _cmd("switch", [_SLUG], aliases=["use"], help="Set the active board for subsequent CLI calls"),
    _cmd("show", aliases=["current"], help="Print the currently-active board slug"),
    _cmd("rename", [_SLUG, _arg("name", help="New display name")],
         help="Change a board's human-readable display name (slug is immutable)"),
    _cmd("set-default-workdir", [
        _SLUG,
        _arg("path", nargs="?", help="Absolute path to use as default workdir. Omit to clear."),
    ], help="Set the default workspace path for tasks on a board"),
    _cmd("export", [
        _arg("slug", nargs="?", help="Board to export (default: the current board)"),
        _arg("-o", "--output", help="Archive path (default: ./<slug>.tar.gz)"),
        _arg("--no-attachments", action="store_true", help="Skip attachment files, keeping the archive small"),
        _arg("--include-logs", action="store_true", help="Include per-task worker logs"),
        _json_flag(),
    ], help="Export a board to a portable .tar.gz archive", description=(
        "Package a board's tasks, comments, links, history, and file attachments into one archive "
        "that can be imported on another machine. Claims, worker PIDs, chat subscriptions, and "
        "paths belonging to this machine are stripped. Workspaces are never included — they are "
        "rebuilt on demand."
    )),
    _cmd("import", [
        _arg("archive", help="Path to the .tar.gz archive"),
        _arg("--as", dest="as_slug", help="Slug for the imported board (default: from the archive)"),
        _arg("--switch", action="store_true", help="Switch to the imported board afterwards"),
        _json_flag(),
    ], help="Import a board archive as a new board", description=(
        "Import a .tar.gz produced by `hermes kanban boards export`. The board always lands as a "
        "NEW board — the slug gains a numeric suffix if it is already taken — so an import can "
        "never overwrite or merge into a board you already have."
    )),
]

# Top-level ``hermes kanban <action>`` records, in ``--help`` order.
_SPECS = [
    _cmd("init", help="Create kanban.db if missing (idempotent)"),
    _cmd("boards", children=("boards_action", _BOARD_SPECS),
         help="Manage kanban boards (one board per project / workstream)",
         description=(
             "Boards let you separate unrelated streams of work (projects, repos, domains) into "
             "isolated queues. Each board has its own DB, workspaces directory, and dispatcher "
             "loop — tasks on one board cannot collide with tasks on another. The first board is "
             "'default' and always exists."
         )),
    _cmd("create", [
        _arg("title", help="Task title"),
        _arg("--body", help="Optional opening post"),
        _arg("--body-file", metavar="PATH",
             help="Read the opening post from a file ('-' = stdin), so bodies with embedded "
                  "newlines or flag-like lines survive shell quoting. "
                  "Mutually exclusive with --body."),
        _arg("--assignee", help="Profile name to assign"),
        _arg("--parent", action="append", default=[], help="Parent task id (repeatable)"),
        _arg("--workspace",
             help="scratch | worktree | worktree:<path> | dir:<path> (default: scratch; "
                  "an explicit 'scratch' also opts out of a project-scoped board's project)"),
        _arg("--branch", help="Branch name for worktree tasks, e.g. wt/t6-wire"),
        _arg("--project",
             help="Link to a project (id or slug). Anchors the task's "
                  "worktree under the project's primary repo with a "
                  "deterministic branch. See `hermes project list`."),
        _TENANT,
        _PRIORITY,
        _arg("--triage", action="store_true",
             help="Park in triage — a specifier will flesh out the spec and promote to todo"),
        _arg("--idempotency-key",
             help="Dedup key. If a non-archived task with this key exists, "
                  "its id is returned instead of creating a duplicate."),
        _arg("--max-runtime",
             help="Per-task runtime cap. Accepts seconds (300) or durations (90s, "
                  "30m, 2h, 1d). When exceeded, the dispatcher SIGTERMs (then "
                  "SIGKILLs) the worker and re-queues the task."),
        _arg("--created-by", default="user", help="Author name recorded on the task (default: user)"),
        _arg("--skill", action="append", default=[], dest="skills",
             help="Skill to force-load into the worker (repeatable). The kanban "
                  "lifecycle is already injected automatically. Example: --skill "
                  "translation --skill github-code-review"),
        _arg("--max-retries", type=int, metavar="N",
             help="Per-task override for the consecutive-failure "
                  f"circuit breaker. Trip on the Nth failure — e.g. --max-retries 1 blocks on the "
                  f"first failure (no retries), --max-retries 3 allows two retries. Omit to use "
                  f"the dispatcher's kanban.failure_limit config (default "
                  f"{kb.DEFAULT_FAILURE_LIMIT})."),
        _arg("--model", dest="model_override",
             help="Pin the worker to this model (passed as -m <model>) without "
                  "changing the profile's configured model. Combine with --provider "
                  "when the model belongs to a different backend than the profile's default."),
        _arg("--provider", dest="provider_override",
             help="Provider the --model belongs to (passed as --provider <name> to "
                  "the worker). Requires --model."),
        _arg("--completion-contract", metavar="CONTRACT",
             help="local-only (default), document-plan or document-docx for signed review, OWNER/REPO or an exact PR URL for CI."),
        _arg("--operator-review", action="store_true", help="Require a signed operator decision on the submitted review"),
        _arg("--goal", action="store_true", dest="goal_mode",
             help="Run the worker in a goal loop: after each turn a judge checks the "
                  "response against the card title/body and, if not done, the worker "
                  "keeps going in the same session until the judge agrees it's "
                  "complete (or the turn budget runs out, which blocks the card for "
                  "review). Best for open-ended cards one shot rarely finishes."),
        _arg("--goal-max-turns", type=int, metavar="N", dest="goal_max_turns",
             help="Turn budget for --goal workers (default 20). Ignored without --goal."),
        _arg("--initial-status", choices=sorted(kb.VALID_INITIAL_STATUSES), default="running",
             help="Initial card status. Use 'blocked' for cards "
                  "that require immediate human ops (R3 gate) "
                  "to skip the brief running-to-blocked transition."),
        _json_flag(help="Emit JSON output"),
    ], help="Create a new task"),
    _cmd("swarm", [
        _arg("goal", help="Swarm goal / final outcome"),
        _arg("--worker", action="append", default=[], metavar="PROFILE:TITLE[:SKILL,SKILL]",
             help="Parallel worker card (repeatable)"),
        _arg("--verifier", required=True, help="Verifier profile"),
        _arg("--synthesizer", required=True, help="Synthesizer/writer profile"),
        _TENANT,
        _PRIORITY,
        _arg("--created-by", help="Creator/anchor profile"),
        _arg("--idempotency-key", help="Dedup key for the root card"),
        _arg("--max-parallel", type=int, help="Maximum simultaneous claimed workers in this swarm"),
        _json_flag(help="Emit JSON output"),
    ], help="Create a Kanban Swarm v1 graph (parallel workers → verifier → synthesizer)"),
    _cmd("list", [
        _arg("--mine", action="store_true", help="Filter by $HERMES_PROFILE as assignee"),
        _arg("--assignee"),
        _arg("--status", choices=sorted(kb.VALID_STATUSES)),
        _arg("--tenant"),
        _arg("--session",
             help="Filter by originating chat/agent session id (set on tasks created from inside an ACP loop)"),
        _arg("--archived", action="store_true", help="Include archived tasks"),
        _json_flag(),
        _arg("--sort", choices=sorted(kb.VALID_SORT_ORDERS.keys()),
             help="Sort order for listed tasks (default: priority)"),
        _arg("--workflow-template-id", metavar="ID", help="Restrict to tasks with this workflow_template_id"),
        _arg("--step-key", dest="current_step_key", metavar="KEY",
             help="Restrict to tasks with this current_step_key"),
    ], aliases=["ls"], help="List tasks"),
    _cmd("show", [_TASK_ID, _json_flag(), *_run_state_args("filter listed runs by task_runs column")],
         help="Show a task with comments + events"),
    _cmd("assign", [_TASK_ID, _arg("profile", help="Profile name (or 'none' to unassign)")],
         help="Assign or reassign a task"),
    _cmd("set-model", [
        _TASK_ID,
        _arg("model", nargs="?", help="Model to pin the worker to (or 'none' to clear the override)"),
        _arg("--provider",
             help="Provider the model belongs to (worker is spawned with "
                  "--provider <name>). Cleared together with the model."),
    ], help="Set or clear a task's model/provider override (takes effect on the next dispatch)"),
    _cmd("reclaim", [_TASK_ID, _RECLAIM_REASON], help="Release an active worker claim on a running task"),
    _cmd("reassign", [
        _TASK_ID,
        _arg("profile", help="New profile name (or 'none' to unassign)"),
        _arg("--reclaim", action="store_true",
             help="Release any active claim before reassigning (required if task is running)"),
        _RECLAIM_REASON,
    ], help="Reassign a task to a different profile, optionally reclaiming first"),
    _cmd("diagnostics", [
        _arg("--severity", choices=["warning", "error", "critical"],
             help="Only show diagnostics at or above this severity"),
        _arg("--task", help="Only show diagnostics for one task id"),
        _json_flag(help="Emit JSON (structured) instead of the default human table"),
    ], aliases=["diag"], help="List active diagnostics on the current board"),
    _cmd("link", [_arg("parent_id"), _arg("child_id")], help="Add a parent->child dependency"),
    _cmd("unlink", [_arg("parent_id"), _arg("child_id")], help="Remove a parent->child dependency"),
    _cmd("claim", [
        _TASK_ID,
        _arg("--ttl", type=int, default=kb.DEFAULT_CLAIM_TTL_SECONDS, help="Claim TTL in seconds (default: 900)"),
    ], help="Atomically claim a ready task (prints resolved workspace path)"),
    _cmd("comment", [
        _TASK_ID,
        _arg("text", nargs="+", help="Comment body"),
        _arg("--author", help="Author name (default: $HERMES_PROFILE or 'user')"),
        _arg("--max-len", type=int, help="Trim the stored comment body to this many characters"),
    ], help="Append a comment"),
    _cmd("attach", [
        _TASK_ID,
        _arg("path", help="Path to the local file to attach"),
        _arg("--content-type", help="MIME type (default: guessed from the file extension)"),
        _arg("--name", help="Stored filename (default: the source file's basename)"),
        _arg("--author", help="uploaded_by label (default: $HERMES_PROFILE or 'user')"),
    ], help="Attach a local file to a task"),
    _cmd("attachments", [_TASK_ID, _json_flag()], help="List a task's attachments"),
    _cmd("record-document-draft", [_TASK_ID, _arg("attachment_id", type=int)],
         help="Record an attached DOCX as a draft on an open production card"),
    _cmd("document-history", [_TASK_ID], help="Show DOCX drafts, submitted reviews, signed finals and project saves"),
    _cmd("document-paragraphs", [_TASK_ID, _arg("attachment_id", type=int), _arg("--start", type=int, default=1),
         _arg("--limit", type=int, default=30), _arg("--sha256", help="Require this source revision"),
         _arg("--excerpts", action="store_true", help="Include short local text excerpts")],
         help="Locate paragraphs in an attached Word source before submitting a document review plan"),
    _cmd("document-dependents", [_TASK_ID, _TENANT, _arg("--source-attachment", type=int)],
         help="Find signed project handoffs citing this published document or a selected input"),
    _cmd("link-document-copy", [_TASK_ID, _TENANT, _arg("--saved-event", type=int, required=True),
         _arg("drive_id"), _arg("item_id"), _arg("--etag", required=True)],
         help="Match a published local DOCX with one selected drive item (delegated Graph token on stdin)"),
    _cmd("inspect-project-pr", [_arg("customer"), _arg("project"), _arg("--tenant", required=True),
         _arg("--workspace", required=True, help="Root of the Git checkout selected in your editor"),
         _arg("--pull-request", required=True, help="Exact GitHub pull request URL")],
         help="Compare one GitHub PR's head with the selected local workspace checkout"),
    _cmd("record-project-entry", [_arg("customer"), _arg("project"), _arg("--tenant", required=True),
         _arg("--workspace"), _arg("--pull-request"), _arg("--pr-revision", help="Revision from inspect-project-pr")],
         help="Record a project requirement, issue or decision from JSON on stdin"),
    _cmd("link-work-project-entry", [_TASK_ID, _arg("customer"), _arg("project"), _arg("entry_key"),
         _arg("--tenant", required=True), _arg("--bind-task", action="store_true", help="Confirm the first customer/project binding")],
         help="Link an existing project history entry to a personal card"),
    _cmd("project-history", [_arg("customer"), _arg("project"), _arg("--tenant", required=True),
         _arg("--kind", choices=("requirement", "issue", "decision")), _arg("--key"),
         _arg("--current", action="store_true", help="Only show entries that have not been superseded"),
         _arg("--before", type=int, help="Page cursor from a previous result"), _arg("--limit", type=int, default=30)],
         help="Look up project records, supporting evidence and superseding entries"),
    _cmd("find-project-documents", [_arg("customer"), _arg("project"), _TENANT,
         _arg("--document-type"), _arg("--query", default="", help="Words in titles, filenames or source URIs"),
         _arg("--limit", type=int, default=30)], help="Find classified, signed document plans and DOCX handoffs"),
    _cmd("search-project-passages", [_arg("customer"), _arg("project"), _arg("query"), _TENANT,
         _arg("--document-type"), _arg("--limit", type=int, default=10), _arg("--before", type=int)],
         help="Find matching paragraphs in retained, signed project Word documents"),
    _cmd("cite-project-passage", [_TASK_ID, _arg("customer"), _arg("project"), _arg("source_task_id"), _TENANT,
         _arg("--approval-event-id", required=True, type=int), _arg("--attachment-id", required=True, type=int),
         _arg("--sha256", required=True), _arg("--paragraph", required=True, type=int), _arg("--excerpt", required=True)],
         help="Attach a selected signed project passage and its attribution to an open document plan"),
    _cmd("prepare-project-search", [_arg("customer"), _arg("project"), _TENANT,
         _arg("--limit", type=int, default=30), _arg("--before", type=int),
         _arg("--forget", action="store_true", help="Remove prepared search data and stop future preparation for this project")],
         help="Prepare local search filters for an authorized project's signed Word files"),
    _cmd("attach-rm", [_arg("attachment_id", type=int)], help="Delete an attachment by id"),
    _cmd("completion-review", [_TASK_ID, _arg("--fleet-id", required=True), _arg("--key-id", required=True)],
         help="Show the card handoff and signing payload for operator approval"),
    _cmd("approve-completion", [_TASK_ID], help="Complete the reviewed card using signed JSON on stdin"),
    _cmd("start-document", [_TASK_ID, _arg("--assignee", help="Profile to assign the DOCX production card")],
         help="Create or find the DOCX production card for a signed document plan"),
    _cmd("find-document-sources", [_arg("directory", help="Local project directory to search"),
         _arg("query", help="Words to match in relative paths"), _arg("--limit", type=int, default=30)],
         help="Find reference files in a project directory by path (JSON)"),
    _cmd("import-document-source", [_TASK_ID, _arg("directory", help="Local project directory"),
         _arg("path", help="Relative path of the selected file")],
         help="Attach a selected source revision to an open plan and record its origin (JSON)"),
    _cmd("import-test-evidence", [_TASK_ID, _arg("environment", help="Configured test evidence environment"),
         _arg("report", help="JUnit report relative to its evidence directory"),
         _arg("--case", required=True, help="Exact JUnit case name"),
         _arg("--classname", default="", help="JUnit class name, if present"),
         _arg("--capture", help="Optional case-bound PNG relative to the same directory")],
         help="Import one previously recorded verification outcome into a document plan"),
    _cmd("find-drive-sources", [_arg("query"), _arg("--drive", help="Search this document library by drive ID"),
         _arg("--site", help="Search the default library of this SharePoint site ID"),
         _arg("--limit", type=int, default=30)],
         help="Search a Microsoft 365 drive using a delegated Graph token on stdin (JSON)"),
    _cmd("import-drive-source", [_TASK_ID, _arg("drive_id"), _arg("item_id"),
         _arg("--etag", help="Require the exact eTag from the selected search result")],
         help="Import a Microsoft 365 source revision with a delegated Graph token on stdin (JSON)"),
    _cmd("find-outlook-mail", [_arg("query", help="Outlook mail search expression"), _arg("--limit", type=int, default=30)],
         help="Find message revisions in the signed-in user's mailbox (Graph token on stdin)"),
    _cmd("find-meeting-times", [_arg("--tenant", required=True),
         _arg("--share-with-task", help="Offer to save the reviewed times on this personal card")],
         help="Find candidate times for an organizer and explicitly selected required participants"),
    _cmd("meeting-candidates", [_TASK_ID, _arg("--tenant", required=True)],
         help="Read the last meeting availability snapshot shared with a personal card"),
    _cmd("review-personal-mail", [_arg("mailbox_id"), _arg("item_id"), _arg("--tenant", required=True),
         _arg("--change-key", required=True), _arg("--task-id", help="Link an existing open personal card"),
         _arg("--replace", help="Current local draft ID when revising an existing draft")],
         help="Classify an incoming message and compose a local reply draft after checking the signed-in mailbox"),
    _cmd("personal-mail-drafts", [_TASK_ID, _arg("--tenant", required=True)],
         help="Review the latest local reply draft for each selected message on the personal card"),
    _cmd("review-teams-work", [_arg("user_id"), _arg("meeting_id"), _arg("transcript_id"),
         _arg("--tenant", required=True, help="Board tenant alias or Microsoft Entra organization GUID")],
         help="Review selected unattributed Teams transcript cues and register personal commitments in a local terminal"),
    _cmd("find-teams-transcripts", [_arg("meeting", help="Graph onlineMeeting ID or numeric invitation ID with --join-id"),
         _arg("--join-id", action="store_true"), _arg("--limit", type=int, default=30)],
         help="List transcripts of one selected Teams meeting (delegated Graph token on stdin)"),
    _cmd("import-teams-transcript", [_TASK_ID, _arg("user_id"), _arg("meeting_id"), _arg("transcript_id"),
         _arg("--representation", choices=("unattributed", "attributed"), default="unattributed")],
         help="Attach a Teams transcript to an open document plan (delegated Graph token on stdin)"),
    _cmd("find-outlook-meetings", [_arg("start", help="ISO 8601 start including UTC offset"),
         _arg("end", help="ISO 8601 end including UTC offset"), _arg("--subject"), _arg("--limit", type=int, default=30)],
         help="Find calendar occurrences in the signed-in user's default calendar (Graph token on stdin)"),
    _cmd("import-outlook-source", [_TASK_ID, _arg("kind", choices=("mail", "meeting")), _arg("mailbox_id"),
         _arg("item_id"), _arg("--change-key", required=True, help="Exact changeKey from the selected search result")],
         help="Import the selected Outlook item revision on an open document plan (Graph token on stdin)"),
    _cmd("save-document", [_TASK_ID, _arg("directory", nargs="?", help="Existing destination project directory"),
         _arg("--project-route", action="store_true", help="Select the folder for the signed classification"),
         _arg("--versioned", action="store_true", help="Keep a final copy named by review event and content hash")],
         help="Save the signed DOCX to a project folder and return its receipt (JSON)"),
    _cmd("track-work", help="Register an identified personal commitment from JSON on stdin"),
    _cmd("review-outlook-work", [_arg("kind", choices=("mail", "meeting")), _TENANT],
         help="Choose and review personal commitments in a local terminal (delegated Graph token on stdin)"),
    _cmd("inspect-outlook-work", _OUTLOOK_WORK, help="Inspect redacted passages of a selected personal-work source"),
    _cmd("track-outlook-work", [*_OUTLOOK_WORK, _arg("--actions-file", required=True, help="Local JSON action selections")],
         help="Verify the Outlook revision and register or link the operator's selected commitments"),
    _cmd("todo-lists", [_arg("--limit", type=int, default=30)],
         help="List the signed-in user's Microsoft To Do lists (delegated Graph token on stdin)"),
    _cmd("planner-tasks", [_arg("--limit", type=int, default=30)],
         help="List basic Planner tasks assigned to the signed-in work or school user (delegated Graph token on stdin)"),
    _cmd("todo-tasks", [_arg("user_id"), _arg("list_id"), _arg("--limit", type=int, default=30)],
         help="List task metadata and revisions in a selected Microsoft To Do list (Graph token on stdin)"),
    _cmd("track-planner", [_arg("user_id"), _arg("plan_id"), _arg("item_id"), *_TRACK_EXTERNAL],
         help="Track one selected assignment from a basic Microsoft Planner plan (delegated Graph token on stdin)"),
    _cmd("track-todo", [_arg("user_id"), _arg("list_id"), _arg("item_id"), *_TRACK_EXTERNAL],
         help="Track one selected To Do revision on the local board (delegated Graph token on stdin)"),
    _cmd("work-detail", [_TASK_ID, _TENANT, _arg("--project-before", type=int, help="Page older linked project entries")],
         help="Show a tracked commitment, source evidence and connected project decisions"),
    _cmd("check-work-sources", [_TASK_ID, _TENANT],
         help="Compare recorded To Do and Planner source revisions using a delegated Graph token on stdin"),
    _cmd("apply-work-source", [_TASK_ID, _TENANT, _arg("--proposal", required=True),
         _arg("--field", required=True, action="append", choices=("due_at", "source_revision"))],
         help="Recheck a Microsoft task and apply only explicitly selected local planning fields"),
    _cmd("work-attention", [_TENANT, _arg("--watch", action="store_true", help="Stream locally until interrupted"),
         _arg("--digest-at", metavar="HH:MM", help="With --watch, group routine work at this profile-local time and stream urgent alerts separately"),
         _arg("--remind-after-minutes", type=int, help="With --digest-at, repeat outstanding urgent alerts after this interval"),
         _arg("--hours", type=int, default=24), _arg("--gap-minutes", type=int, default=15),
         _arg("--interval", type=int, default=30, help="Seconds between board change checks")],
         help="Explain personal work suggestions and which are deferred for the current situation"),
    _cmd("work-presence", [_arg("mode", choices=("auto", "available", "focus", "meeting", "away")), _TENANT,
         _arg("--until", help="Optional expiry with UTC offset")], help="Set presence for local work suggestions"),
    _cmd("work-attention-calendar", [_TENANT, _arg("--until", help="End of the Outlook window including UTC offset"),
         _arg("--for-planning", action="store_true", help="Also allow personal plans to use this saved availability until expiry"),
         _arg("--clear", action="store_true", help="Remove the saved calendar snapshot")],
         help="Import availability until a selected time using a delegated Graph token on stdin, or clear it"),
    _cmd("work-attention-report", [_TENANT, _arg("--days", type=int, default=7)],
         help="Summarize observed suggestion presentations and explicit feedback"),
    _cmd("work-feedback", [_TASK_ID, _arg("key"), _arg("reaction", choices=("useful", "used", "dismiss", "snooze", "poor-timing")),
         _TENANT, _arg("--until", help="Future timestamp for snooze or poor-timing")],
         help="Record feedback about one work suggestion"),
    _cmd("support-log", [_TASK_ID, _TENANT], help="Record a customer support observation or investigation interval from JSON on stdin"),
    _cmd("review-support-inquiry", [_TASK_ID, _arg("mailbox_id"), _arg("item_id"), _arg("--change-key", required=True),
         _arg("--tenant", required=True)], help="Review stated intent, symptoms, affected service and requirements in a pinned incoming email"),
    _cmd("support-hypotheses", [_TASK_ID, _TENANT], help="Inspect proposed causes, cited observations, results and open questions"),
    _cmd("review-support-hypothesis", [_TASK_ID, _arg("hypothesis"), _TENANT, _arg("--key", required=True),
         _arg("--outcome", choices=("supported", "contradicted", "inconclusive"), required=True),
         _arg("--reason", required=True), _arg("--evidence", action="append"), _arg("--attempt", action="append"),
         _arg("--unknown", help="Outstanding question, required for inconclusive results"), _arg("--replaces")],
         help="Assess a proposed cause using recorded support evidence and actual investigation attempts"),
    _cmd("support-information", [_TASK_ID, _TENANT], help="Show questions, delivery references, received evidence and resumption"),
    _cmd("ask-support-information", [_TASK_ID, _TENANT, _arg("--key", required=True), _arg("--from", dest="contact", required=True),
         _arg("--reason", required=True), _arg("--question", required=True)],
         help="Prepare and display a question immediately on this support case"),
    _cmd("mark-support-question-delivered", [_TASK_ID, _TENANT, _arg("--key", required=True), _arg("--request", required=True),
         _arg("--reference", required=True), _arg("--observed-at", required=True), _arg("--summary", required=True)],
         help="Record evidence that an operator already delivered the selected question"),
    _cmd("receive-support-information", [_TASK_ID, _TENANT, _arg("--key", required=True), _arg("--request", required=True),
         _arg("--from", dest="contact", required=True), _arg("--observed-at", required=True),
         _arg("--evidence", action="append"), _arg("--reference", help="Reference for newly received material"),
         _arg("--source-type", choices=("microsoft", "internal", "test", "community", "customer-environment", "past-case")),
         _arg("--summary", required=True)],
         help="Record a reply with linked case evidence against one outstanding question"),
    _cmd("resume-support-information", [_TASK_ID, _TENANT, _arg("--key", required=True), _arg("--request", required=True),
         _arg("--receipt", action="append", required=True), _arg("--reason", required=True)],
         help="Accept received information and resume the selected question's investigation"),
    _cmd("service-health-issues", [_arg("organization_id", help="Expected Microsoft Entra organization GUID"),
         _arg("--limit", type=int, help="Maximum results when listing (default 30)"),
         _arg("--issue-id", help="Read one known Microsoft incident or advisory ID directly")],
         help="Review a known service health issue or list notices for the selected organization"),
    _cmd("check-service-health", [_TASK_ID, _TENANT], help="Recheck the provider's current notices for this customer case"),
    _cmd("attach-service-health", [_TASK_ID, _arg("organization_id"), _arg("user_id"), _arg("issue_id"), _TENANT,
         _arg("--revision", required=True), _arg("--claim", help="Optional local support claim key")],
         help="Verify a selected service health issue and attach its metadata to the tenant's support case"),
    _cmd("find-learn-docs", [_arg("query", help="Public search terms chosen by the operator"), _arg("--limit", type=int, default=10)],
         help="Search official Microsoft Learn articles anonymously"),
    _cmd("refresh-work-research", [_TENANT], help="Prepare the next due, configured official research topic"),
    _cmd("attach-work-research", [_TASK_ID, _arg("plan_id"), _TENANT, _arg("--topic-id", required=True),
         _arg("--revision", required=True)], help="Attach selected official research to this work's open document plan"),
    _cmd("inspect-learn-doc", [_arg("url")], help="Inspect the selected public Learn article, update dates and revision"),
    _cmd("check-learn-evidence", [_TASK_ID, _TENANT], help="Compare pinned Learn articles and identify draft citations on this case"),
    _cmd("review-learn-evidence", [_TASK_ID, _arg("evidence_key"), _arg("--observation", required=True),
         _arg("--decision", choices=("retain", "revise", "defer"), required=True), _TENANT],
         help="Recheck one selected Learn observation and record a local operator assessment from JSON on stdin"),
    _cmd("attach-learn-evidence", [_TASK_ID, _arg("url"), _arg("--revision", required=True), _TENANT],
         help="Pin a selected Learn article to a customer case with the operator's local evidence summary on stdin"),
    _cmd("support-status", [_TASK_ID, _TENANT], help="Show support history, evidence and escalation state"),
    _cmd("support-brief", [_TASK_ID, _TENANT,
         _arg("--evidence", action="append", default=[], metavar="KEY", help="Include this evidence summary in the customer reply"),
         _arg("--reply-only", action="store_true", help="Print only the prepared customer reply text")],
         help="Prepare an investigation brief and a local customer reply for operator review"),
    _cmd("support-estimate", [_TASK_ID, _TENANT], help="Set the linked inquiry and estimated human support effort from JSON on stdin"),
    _cmd("support-crm-review", [_TASK_ID, _TENANT], help="Review the CRM target, estimate, pending values and last confirmed receipt"),
    _cmd("correct-support-crm", [_TASK_ID, _TENANT, _arg("--preview", action="store_true")],
         help="Preview or record a version-pinned local CRM correction from JSON on stdin"),
    _cmd("support-crm-deliver", [_TASK_ID, _TENANT,
         _arg("--preview", action="store_true", help="Show the queued CRM request bodies locally, before delivery")],
         help="Preview or deliver pending case versions in order"),
    _cmd("support-sync-replies", [_TASK_ID, _TENANT, _arg("--reply-id", help="Check a specific immutable Outlook sent message ID")],
         help="Queue CRM changes for verified sent replies using a delegated Graph token on stdin"),
    _cmd("update-work", [_TASK_ID, _TENANT], help="Update planning or reply tracking from JSON on stdin"),
    _cmd("correct-work-source", [_TASK_ID, _TENANT], help="Correct a source revision, evidence or task link from JSON on stdin"),
    _cmd("work-brief", [_TENANT, _arg("--hours", type=int, default=24, help="Upcoming deadline window in hours"),
         _arg("--explain-task", metavar="TASK_ID", help="Explain one open personal commitment and its last recorded alert"),
         _arg("--suggestion-key", help="Limit the explanation to the selected alert key"),
         _arg("--history-days", type=int, help="Include closed-card timings, repeated titles and block events over 1-366 days")],
         help="List personal work, deadline risks, outstanding replies, clarification and approvals"),
    _cmd("prepare-work-document", [_TASK_ID, _TENANT, _arg("--proposal", required=True, help="Proposal ID from work-brief")],
         help="Prepare a document plan and editable draft outline for the selected commitment"),
    _cmd("work-plan-preferences", [_TENANT, _arg("--focus", nargs=2, metavar=("START", "END"), help="Daily HH:MM focus window"),
         _arg("--zone", help="IANA time zone for the focus window"), _arg("--category-order", nargs="+",
         choices=("routine", "customer", "important-project")), _arg("--allocation", choices=("earliest", "uninterrupted")),
         _arg("--clear", action="store_true")], help="Read, update or clear your local scheduling preferences"),
    _cmd("work-plan", [_arg("start", help="Working interval start including UTC offset"),
         _arg("end", help="Working interval end including UTC offset"), _TENANT,
         _arg("--saved-calendar", action="store_true", help="Use availability explicitly saved for planning")],
         help="Propose focus blocks using Outlook calendar availability (delegated Graph token on stdin)"),
    _cmd("document-status", [_TASK_ID, _arg("--review-event", type=int, help="Earlier review event ID (default: latest)"),
         _arg("--check-teams-sources", action="store_true", help="Compare selected Teams transcript contents (delegated Graph token on stdin)"),
         _arg("--saved-directory", help="Reopen the signed DOCX saved to this project folder and report its current state"),
         _arg("--saved-event", type=int, help="Reopen the project DOCX at the exact URI recorded in this save event"),
         _arg("--versioned", action="store_true", help="With --saved-directory, inspect the versioned final copy"),
         _arg("--source-directory", help="Compare imported originals inside this local project directory and list dependent outputs"),
         _arg("--check-test-sources", action="store_true", help="Compare recorded JUnit reports and captures in their configured environment"),
         _arg("--check-research-sources", action="store_true", help="Recheck official Learn revisions captured for upcoming work"),
         _arg("--check-drive-sources", action="store_true", help="Compare Microsoft 365 item eTags using a delegated Graph token on stdin"),
         _arg("--check-outlook-sources", action="store_true", help="Compare Outlook change keys using a delegated Graph token on stdin")],
         help="Reopen a reviewed DOCX and compare the saved attachments with the recorded versions (JSON)"),
    _cmd("complete", [
        _arg("task_ids", nargs="+", help="One or more task ids (only --result applies to all of them)"),
        _arg("--result", help="Result summary"),
        _arg("--summary",
             help="Structured handoff summary for downstream tasks. Falls back to --result if omitted."),
        _arg("--metadata",
             help='JSON dict of structured facts (e.g. \'{"changed_files": [...], '
                  '"tests_run": 12}\'). Stored on the closing run.'),
        _arg("--force", action="store_true",
             help="Override the live-claim guard: complete a running, claimed task "
                  "even without owning its run (closes the worker's run)."),
    ], help="Mark one or more tasks done"),
    _cmd("edit", [
        _TASK_ID,
        _arg("--title", help="Replace the task title"),
        _arg("--body", help="Replace the task body"),
        _arg("--priority", type=int, help="Replace the task priority"),
        _arg("--result", help="Backfilled task result text for a done task"),
        *_STEP_HANDOFF,
    ], help="Edit task fields or recovery fields on an already-completed task"),
    _cmd("block", [
        _TASK_ID,
        _arg("reason", nargs="*", help="Reason (also appended as a comment)"),
        _bulk_ids("block"),
        _arg("--kind", choices=sorted(kb.VALID_BLOCK_KINDS),
             help="Typed block reason. 'dependency' waits in todo (auto-promoted when "
                  "parents finish, no human); 'needs_input'/'capability' go to "
                  "blocked for a human; 'transient' marks a maybe-flaky failure. "
                  "Repeated same-kind re-blocks after unblock route the task to "
                  "triage to break unblock loops. Omit for a generic block."),
    ], help="Mark one or more tasks blocked"),
    _cmd("schedule", [
        _TASK_ID,
        _arg("reason", nargs="*", help="Reason/timing note (also appended as a comment)"),
        _bulk_ids("schedule"),
    ], help="Park one or more tasks in Scheduled (waiting on time, not human input)"),
    _cmd("unblock", [
        _reason("Optional reason/note — recorded as a comment before unblocking. Quote multi-word reasons."),
        _TASK_IDS,
    ], help="Return blocked/scheduled tasks to ready, or todo while parents remain open"),
    _cmd("return-manual-work", [_TASK_ID, _TENANT,
         _arg("--cancel-request", required=True, help="Original signed cancellation request ID"),
         _arg("--summary", required=True, help="Your changes and the next step for the assigned profile")],
         help="Hand an acknowledged cancelled task back to its worker with your corrections"),
    _cmd("request-review", [
        _TASK_ID,
        _arg("--summary", help="What was implemented and how it was verified — shown to the reviewer."),
        _arg("--reviewer", help="Optional reviewer profile; reassigns the task before review dispatch."),
        _arg("--metadata", help="JSON object with structured reviewer handoff facts."),
        _arg("--force", action="store_true",
             help="Override the live-claim guard: move a running, claimed "
                  "task to review even without owning its run (clears the worker's claim)."),
    ], help="Move a task to 'review' (implementation done, awaiting review) — NOT a block"),
    _cmd("request-changes", [_TASK_ID, _arg("reason", nargs="+", help="Concrete changes required before re-review")],
         help="Reviewer verdict: return the active review run to its implementer"),
    _cmd("reopen-review", [
        _TASK_IDS,
        _reason("Optional reason/note — recorded as a comment before reopening. Quote multi-word reasons."),
    ], help="Send one or more review tasks back for changes (review -> ready/todo)"),
    _cmd("promote", [
        _TASK_ID,
        _arg("reason", nargs="*", help="Audit-trail reason (recorded on the task_events row)"),
        _bulk_ids("promote"),
        _arg("--dry-run", action="store_true", help="Validate the promotion without mutating state"),
        _arg("--json", dest="json", action="store_true", help="Emit machine-readable JSON result"),
    ], help="Manually move one or more todo/blocked tasks to ready (recovery path)"),
    _cmd("archive", [
        _arg("task_ids", nargs="*", help="Task ids to archive (default mode)"),
        _arg("--rm", dest="purge_ids", nargs="+",
             help="Permanently delete already-archived task ids from the board"),
    ], help="Archive one or more tasks"),
    _cmd("tail", [_TASK_ID, _arg("--interval", type=float, default=1.0)], help="Follow a task's event stream"),
    _cmd("dispatch", [
        _arg("--dry-run", action="store_true", help="Don't actually spawn processes; just print what would happen"),
        _arg("--max", type=int, help="Cap number of spawns this pass"),
        _arg("--failure-limit", type=int, default=kbd.DEFAULT_FAILURE_LIMIT,
             help=f"Auto-block a task after this many consecutive non-success attempts "
                  f"(spawn_failed, timed_out, or crashed; default: {kbd.DEFAULT_FAILURE_LIMIT})"),
        _json_flag(),
    ], help="One dispatcher pass: reclaim stale, promote ready, spawn workers"),
    _cmd("daemon", [
        _arg("--interval", type=float, default=60.0, help="Seconds between dispatch ticks (default: 60)"),
        _arg("--max", type=int, help="Cap number of spawns per tick"),
        _arg("--failure-limit", type=int, default=kbd.DEFAULT_FAILURE_LIMIT),
        _arg("--pidfile", help="Write the daemon's PID to this file on start"),
        _arg("--verbose", "-v", action="store_true", help="Log each tick's outcome to stdout"),
        # Escape hatch for hosts that truly cannot run the gateway; hidden from
        # --help so nobody casually keeps the double-dispatcher pattern alive.
        _arg("--force", action="store_true", help=argparse.SUPPRESS),
    ], help="DEPRECATED — dispatcher now runs in the gateway. Use `hermes gateway start`."),
    _cmd("watch", [
        _arg("--assignee", help="Only show events for tasks assigned to this profile"),
        _arg("--tenant", help="Only show events from tasks in this tenant"),
        _arg("--kinds",
             help="Comma-separated event kinds to include (e.g. 'completed,blocked,gave_up,crashed,timed_out')"),
        _arg("--interval", type=float, default=0.5, help="Poll interval in seconds (default: 0.5)"),
    ], help="Live-stream task_events to the terminal (Ctrl+C to exit)"),
    _cmd("stats", [_json_flag()], help="Per-status + per-assignee counts + oldest-ready age"),
    _cmd("notify-subscribe", [
        _TASK_ID,
        *_NOTIFY_TARGET,
        _arg("--user-id"),
        _arg("--user-id-alt"),
        _arg("--chat-type", choices=("dm", "group", "channel", "thread"),
             help="Originating source chat_type, recorded so the active-wake delivery "
                  "modes resolve the operator's real session. Omit to leave an "
                  "existing sub unchanged (new subs default to 'dm')."),
        _arg("--parent-chat-id",
             help="Parent channel ID for a thread or forum post, used for multiplex profile routing."),
        _arg("--guild-id",
             help="Discord guild ID, used for multiplex profile routing."),
        _arg("--notifier-profile",
             help="Profile gateway that owns/delivers this subscription (default: active profile)"),
        # choices: single source of truth shared with the DB/watcher enum.
        _arg("--delivery-mode", choices=kbn._NOTIFY_DELIVERY_MODES,
             help="How the kanban-notifier reacts to terminal events for this "
                  "subscription: 'notify' (passive message only; default), "
                  "'notify+wake' (message AND wake the destination gateway agent so "
                  "it reads the full board context and replies in its own voice), or "
                  "'wake' (wake the agent only, no passive message). Omit to leave an "
                  "existing subscription's mode unchanged (new subs default to 'notify')."),
    ], help="Subscribe a gateway source to a task's terminal events (used by /kanban subscribe in the gateway adapter)"),
    _cmd("notify-list", [_arg("task_id", nargs="?"), _json_flag()],
         help="List notification subscriptions (optionally for a single task)"),
    _cmd("notify-unsubscribe", [_TASK_ID, *_NOTIFY_TARGET], help="Remove a gateway subscription from a task"),
    _cmd("log", [_TASK_ID, _arg("--tail", type=int, help="Only print the last N bytes")],
         help="Print the worker log for a task (from <kanban-root>/kanban/logs/)"),
    _cmd("runs", [_TASK_ID, _json_flag(), *_run_state_args("filter runs by task_runs column")],
         help="Show attempt history for a task (one row per run: profile, outcome, elapsed, summary)"),
    _cmd("heartbeat", [
        _TASK_ID,
        _arg("--note", help="Optional short note attached to the heartbeat event"),
    ], help="Emit a heartbeat event for a running task (worker liveness signal)"),
    _cmd("assignees", [_json_flag()],
         help="List known profiles + per-profile task counts (union of ~/.hermes/profiles/ and current assignees on the board)"),
    _cmd("context", [_TASK_ID],
         help="Print the full context a worker sees for a task (title + body + parent results + comments)."),
    _cmd("specify", _triage_sweep_args("specify", "Specify", "specifier"),
         help="Flesh out a triage-column task into a concrete spec (title + "
              "body) and promote it to todo. Uses the auxiliary LLM "
              "configured under auxiliary.triage_specifier."),
    _cmd("routing-status", [_TASK_ID, _TENANT], help="Show a decomposition decision, assigned specialists and current graph limits"),
    _cmd("decompose", _triage_sweep_args("decompose", "Decompose", "decomposer"),
         help="Decompose a triage-column task into a graph of child tasks "
              "routed to specialist profiles by description. Falls back "
              "to specify-style single-task promotion when the task "
              "doesn't benefit from fan-out. Uses auxiliary.kanban_decomposer."),
    _cmd("gc", [
        _arg("--event-retention-days", type=_nonnegative_int, default=30,
             help="Delete task_events older than N days for terminal tasks (default: 30; 0 disables)"),
        _arg("--log-retention-days", type=_nonnegative_int, default=30,
             help="Delete worker log files older than N days (default: 30; 0 disables)"),
    ], help="Garbage-collect archived-task workspaces, old events, and old logs"),
    _cmd("repair", [_json_flag(help="Emit the repair report as JSON")],
         help="Check kanban.db integrity and auto-repair index-only corruption",
         description=(
             "Runs PRAGMA integrity_check on the board's DB and reports the result. When the "
             "failure consists only of index-scoped errors ('wrong # of entries in index <name>' / "
             "'row N missing from index <name>'), the corrupt file is quarantined to a "
             ".corrupt.<hash>.bak sibling first and the damaged indexes are rebuilt with REINDEX — "
             "the same narrow auto-repair the connect-time guard applies. Any other corruption "
             "class is reported and left untouched (fail-closed). Exits 0 when the DB is healthy "
             "or was repaired, non-zero when it is still corrupt."
         )),
]


def build_parser(parent_subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Attach the ``kanban`` subcommand tree; returns the ``kanban`` parser."""
    kanban_parser = parent_subparsers.add_parser(
        "kanban",
        help="Multi-profile collaboration board (tasks, links, comments)",
        description="Durable SQLite-backed task board shared across Hermes profiles. "
                    "Tasks are claimed atomically, can depend on other tasks, and "
                    "are executed by a named profile in an isolated workspace. "
                    "See https://hermes-agent.nousresearch.com/docs/user-guide/features/kanban.",
    )
    # --board scopes every subcommand to one board's DB; when omitted the
    # resolution is HERMES_KANBAN_BOARD, then the persisted current-board
    # file, then "default" (kanban_db.get_current_board()).
    kanban_parser.add_argument("--board", default=None, metavar="<slug>",
                               help="Board slug to operate on. Defaults to the current board (set "
                                    "via `hermes kanban boards switch <slug>` or the "
                                    "HERMES_KANBAN_BOARD env var). Use `hermes kanban boards "
                                    "list` to see all boards.")
    _add_commands(kanban_parser.add_subparsers(dest="kanban_action"), _SPECS)
    kanban_parser.set_defaults(_kanban_parser=kanban_parser)
    return kanban_parser
