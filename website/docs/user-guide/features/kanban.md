---
sidebar_position: 12
title: "Kanban (Multi-Agent Board)"
description: "Durable SQLite-backed task board for coordinating multiple Hermes profiles"
---

# Kanban — Multi-Agent Profile Collaboration

> **Want a walkthrough?** Read the [Kanban tutorial](./kanban-tutorial) — four user stories (solo dev, fleet farming, role pipeline with retry, circuit breaker) with dashboard screenshots of each. This page is the reference; the tutorial is the narrative.

Hermes Kanban is a durable task board, shared across all your Hermes profiles, that lets multiple named agents collaborate on work without fragile in-process subagent swarms. Every task is a row in `~/.hermes/kanban.db`; every handoff is a row anyone can read and write; every worker is a full OS process with its own identity.

### Completion checkpoints before the iteration cap

Dispatcher-owned workers get one checkpoint notice near 90% of their finite iteration
budget, attached to a fresh tool result while another tool-capable call remains. Use
`agent.budget_warning_ratio` to choose an earlier threshold. Tiny budgets warn no later
than their penultimate iteration; a one-iteration run has no pre-cap checkpoint window.
The notice is saved in the session transcript before the next request. Workers should
call `kanban_complete` only after verifying the task contract, or persist a progress
comment and continue. A commit or diff alone never automatically completes a task.

The hard cap, toolless final summary, and consecutive-failure circuit breaker are
unchanged: workers that still exhaust their budget remain subject to bounded retries.
This is a reporting opportunity, not a guarantee that a model will heed the notice.
Ordinary conversations and delegated children do not inherit the automatic Kanban
checkpoint; their iteration warning remains opt-in.

### Two surfaces: the model talks through tools, you talk through the CLI

The board has two front doors, both backed by the same `~/.hermes/kanban.db`:

- **Agents drive the board through a dedicated `kanban_*` toolset** — `kanban_show`, `kanban_list`, `kanban_complete`, `kanban_request_review`, `kanban_request_changes`, `kanban_block`, `kanban_heartbeat`, `kanban_comment`, `kanban_attach`, `kanban_attach_url`, `kanban_attachments`, `kanban_create`, `kanban_link`, `kanban_unblock`. The dispatcher spawns each worker with these tools already in its schema; orchestrator profiles can also enable the `kanban` toolset explicitly. The model reads and routes tasks by calling tools directly, *not* by shelling out to `hermes kanban`. See [How workers interact with the board](#how-workers-interact-with-the-board) below.
- **You (and scripts, and cron) drive the board through `hermes kanban …`** on the CLI, `/kanban …` as a slash command, or the dashboard. These are for humans and automation — the places without a tool-calling model behind them.

Both surfaces route through the same `kanban_db` layer, so reads see a consistent view and writes can't drift. The rest of this page shows CLI examples because they're easy to copy-paste, but every CLI verb has a tool-call equivalent the model uses.

This is the shape that covers the workloads `delegate_task` can't:

- **Research triage** — parallel researchers + analyst + writer, human-in-the-loop.
- **Scheduled ops** — recurring daily briefs that build a journal over weeks.
- **Digital twins** — persistent named assistants (`inbox-triage`, `ops-review`) that accumulate memory over time.
- **Engineering pipelines** — decompose → implement in parallel worktrees → review → iterate → PR.
- **Fleet work** — one specialist managing N subjects (50 social accounts, 12 monitored services).

The eight canonical collaboration patterns are catalogued in [Collaboration patterns](#collaboration-patterns) below.

## PR completion contracts

Declare PR work at creation with `--completion-contract OWNER/REPO` (or an exact
`https://github.com/OWNER/REPO/pull/123` URL for existing work). `kanban_create`
accepts the same `completion_contract`. Use `local-only` for intentionally local
work; existing and undeclared cards retain that default. Prose URLs are not policy.

After publishing, pass `metadata.published_pr` to completion. The first matching
URL binds the card permanently; retries cannot substitute a green sibling PR.
CLI `show --json` and `kanban_show` expose the persisted contract.

The shared `complete_task` boundary covers worker tools, CLI, review approval and
dashboard completion. It reads classic branch protection and active ruleset
required contexts, paginates exact-head check runs and legacy statuses, then
re-reads the PR head/base. Optional failed/skipped telemetry does not veto accepted
required checks. Missing, pending, failed, cancelled, timed-out, stale, skipped or
neutral **required** evidence cannot complete the card. Neither can zero-run
acceptance, unreadable policy or GitHub API failures. A repository without required
checks needs a local-only contract. `gh` must be authenticated with read access to
the repository's checks and rules; no remote writes are performed by this gate.
Acceptance reads run as the **assignee profile's** `gh` login — its `GH_TOKEN` /
`GH_CONFIG_DIR` from the profile's own `.env`, never the ambient login of the
process completing the card. On multi-profile hosts (one GitHub identity per
org), sign `gh` in per profile (`GH_CONFIG_DIR` in that profile's `.env`). The
token must live in the profile's `.env` (or a configured secret source): a
`GH_TOKEN` merely exported in the shell or a systemd unit is scrubbed from the
`gh` child and never re-added. An assignee profile with no `gh` login of its
own — or one that no longer exists — is refused `not logged in` rather than
falling through to `~/.config/gh`; unassigned cards still use the ambient
login. A login that cannot see the repository is rejected with
`classification=auth`, naming the profile and repository, instead of a
retryable infra failure.

Rejection retains the active card and workspace. Durable `pr_acceptance` events
store PR URL, SHA, required contexts, check IDs/URLs, classifications and recovery
instructions; `last_failure_error` surfaces the next step. Fix failures, rerun
infrastructure checks or wait, then retry completion. Use `kanban_block` when
human action is needed. Generic GitHub `failure` cannot establish whether a test
or artifact upload failed; inspect its retained URL. Explicit infrastructure
conclusions and API failures are classified separately. No extra worker is spawned.

Receipt persistence and the terminal write recheck run/status/contract ownership
under one SQLite lock: a reclaimed worker cannot complete or attach acceptance to
the new run. The final GitHub read is a completion-time snapshot, not a distributed
transaction or a continuous post-completion monitor. This is a single-user lifecycle
guard, not OS isolation against arbitrary direct database writes. GitHub Enterprise
is not covered. Related publication/lifecycle work: #91230, #84254, #52311; local
verification and publication alone are not remote acceptance.

## Reading work state

`hermes kanban show <id> --json` reports a common `work_state` for the card, each
worker attempt, and each recorded event. For example, if a worker crashes and the
card returns to `ready`, the attempt shows `failed` and the card shows `planned`.
A card submitted for operator approval shows `awaiting_approval` until a decision.
`/goal status` uses the same term when a goal requires confirmation.

Events report the card state at the moment the event was inserted. Events that
predate state recording have a null `work_state`. The native card `status` and
attempt `outcome` remain available for workflow-specific details.

## Operator-approved completion

Create a card with `hermes kanban create "Release handoff" --operator-review` when its result
needs an operator's decision. The worker submits a summary using `kanban_request_review` or
`hermes kanban request-review TASK_ID --summary "..."`. The card stays in review until an
operator accepts it or reopens it for changes. Ordinary completion and `complete --force`
cannot close this card.

From the same board on the Adele WSL host, export the review:

```sh
hermes kanban completion-review TASK_ID --fleet-id FLEET --key-id KEY > review.json
```

The `review` object includes the board path, card, submitted run, comments, parent IDs and
attachment records. Attachment records identify the stored files. Inspect file contents
separately if your decision depends on them. On the operator's signing device, inspect this
object and verify that its SHA-256 equals `sign.params.review_digest`. For both hashing the
review and signing the `sign` object, use the ASCII bytes produced by
`json.dumps(obj, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")`.
Verify the verb, fleet, card and expiry. Sign the canonical `sign` bytes with Ed25519.
Save the fields of `sign.params` plus the base64-encoded signature in `signed.json`.

```sh
hermes kanban approve-completion TASK_ID < signed.json
```

The operator's key must have `adele-kanban-completion-approve` permission for the fleet in
the root-owned `/etc/adele/fleet-operators.json`. Decisions expire after 15 minutes.
A change to the reviewed handoff requires a new signature. A successful approval records
the signer and decision on the card and preserves the submitted summary for downstream work.
Use `hermes kanban reopen-review TASK_ID` to return the card to its implementer.

## Kanban vs. `delegate_task`

They look similar; they are not the same primitive.

| | `delegate_task` | Kanban |
|---|---|---|
| Shape | Tool call that runs child agents inside the calling session | Durable message queue + state machine |
| Parent | Gets a handle at once and the result as a later message. Sessions that cannot receive a later message (one-shot runs, cron jobs, Kanban workers) and nested orchestrators wait in the call | Gets a task id at once. A gateway, TUI or Desktop chat that creates a task is subscribed to its completion and block events by default; a classic CLI, cron or scripted create is not, and the result's `subscribed` flag says which |
| Child identity | Anonymous subagent | Named profile with persistent memory |
| Resumability | A finished or stopped child continues on its own conversation with `action="continue"`. Automatic resume is opt-in (`delegation.auto_resume`) | Block → unblock → re-run; crash → reclaim |
| Human in the loop | The child cannot ask questions. You can steer or stop it while it runs | Comment / unblock at any point |
| Agents per task | One subagent per task; one call takes several tasks | N agents over task's life (retry, review, follow-up) |
| Audit trail | Each child's transcript is stored as a session under the parent's. The parent's context holds only the child's summary | Rows in SQLite until the task is deleted. `hermes kanban gc` prunes old events of done and archived tasks |
| Coordination | Hierarchical (caller → callee) | Any profile reads and comments on any task on the board. A dispatched worker changes only its own card |

**One-sentence distinction:** `delegate_task` runs child agents inside one conversation and returns their summaries to it; Kanban is a work queue where every handoff is a row any profile (or human) can read.

:::caution Don't link a support card to the card it is meant to unblock
A worker that is blocked on `t_parent` and creates a support card for the missing piece must **not** `kanban_link(t_parent, t_support)`: the link makes the support card a *child* of the blocked parent, so it is gated behind the parent it exists to unblock and neither card ever runs. Reference the parent id in the support card's body instead. `link`/`kanban_link` report `gated: true` and record a `dependency_wait` event when they demote a `ready` child (and `kanban_create` with `parents` does the same when it parks the new card), so the deadlock is visible on the board; `hermes kanban unlink <parent> <child>` releases it.
:::

**Use `delegate_task` when** the result belongs in the parent's own context, the work can end with the session, and no other profile or person needs to pick it up.

**Use Kanban when** work crosses agent boundaries, needs to survive restarts, might need human input, might be picked up by a different role, or needs to be discoverable after the fact.

They also coexist inside one run. A kanban task executes in an isolated managed worker under the profile's gateway, and its `delegate_task` children are reserved by that gateway under the worker's execution: each child gets its own session (listed as a subagent of the card's session), counts against `delegation.max_concurrent_children` and `delegation.max_spawn_depth`, returns its result inside the card's turn, and ends with the worker. If the gateway goes down mid-child, the child is retired, never resumed. Work that must outlive the gateway, or needs its own reviewer, still belongs in child cards (`kanban_create` with `parents`).

## Track personal commitments

To coordinate a Microsoft 365 meeting, start with `/kanban find-meeting-times --tenant TENANT`
in chat or use this command in the local operator terminal:

```powershell
az account get-access-token --resource-type ms-graph --query accessToken -o tsv | hermes kanban find-meeting-times --tenant TENANT
```

Use the signed-in organizer's work or school account and a delegated token with
`Calendars.Read.Shared` plus access to the signed-in account and organization
identities. Select the Entra organization GUID or its `outlook_work_organizations`
alias. Enter the required participants, duration and one or more working windows
with UTC offsets. Confirm the addresses and windows before submitting the
availability search. Hermes accepts suggestions inside those windows only when
the organizer and every requested address are explicitly free. A missing or
unknown calendar can leave the search with no confirmed candidates.
The query uses attendees' primary calendars and work hours. [Microsoft Graph meeting-time suggestions](https://learn.microsoft.com/en-us/graph/api/user-findmeetingtimes?view=graph-rest-1.0)

To consult options later, add `--share-with-task TASK_ID` and confirm after
reviewing the results. Then use `/kanban meeting-candidates TASK_ID --tenant TENANT`
in chat. The card keeps the check time, candidate intervals, duration and attendee
count. This is a snapshot; availability may change. The organizer books the
chosen time separately.

For an interactive Outlook commitment review, open a local terminal with an already signed-in,
delegated Microsoft Graph token provider. With Azure CLI, use:

```powershell
az account get-access-token --resource-type ms-graph --query accessToken -o tsv | hermes kanban review-outlook-work mail
```

Use `meeting` to choose a calendar occurrence, `--tenant TENANT` to check a
board tenant, and `hermes kanban --board BOARD review-outlook-work` to select
a board. The provider writes the token directly to stdin. The review reads
operator answers from the controlling terminal. In chat, `/kanban
review-outlook-work mail` displays the local command.

Confirm the displayed board, organization and mailbox before searching. Pick a
result by number and select one or more passages. Give each promise a stable
key and an ownership decision. For your own work, enter the title and category
or link an existing card. Review the choices together and type `yes` to apply
them. Hermes rereads the selected Outlook item and checks its change key
before recording the choices in one local transaction. An account lacking the
required delegated permissions must use an authorized token provider.

For a scripted review, choose a message with `find-outlook-mail` or a calendar occurrence with
`find-outlook-meetings`. To read that selection locally, pipe the same user's delegated
Graph token into `hermes kanban inspect-outlook-work mail MAILBOX_ID ITEM_ID
--change-key CHANGE_KEY [--tenant TENANT]`. Use `meeting` for a calendar occurrence.
It returns the sender or organizer, the subject and numbered, redacted body passages
from that exact version. Reading an item does not register a task.
Body access requires delegated `Mail.Read` or `Calendars.Read`, plus `User.Read`
for identity. A tenant-scoped board checks the Graph organization GUID. Configure
`kanban.outlook_work_organizations` for local aliases; unscoped intake checks the
signed-in mailbox without claiming an organization.

Copy the returned `selection_id` into a local JSON file and select a quote from
each passage that identifies an action. Use line 0 for the subject. For example:

```json
{
  "selection_id": "SELECTION_ID",
  "actions": [
    {"action_key":"send-schedule","line":2,"quote":"I will send the schedule","title":"Send the schedule","disposition":"mine"},
    {"action_key":"check-capacity","line":4,"quote":"Can someone check capacity?","disposition":"unclear"}
  ]
}
```

Pipe the delegated token to `hermes kanban track-outlook-work` with the same source
arguments and `--actions-file PATH`. Each quote must match the specified redacted
passage when the command rereads the same mailbox item and revision. Use a stable
key for each distinct promise. `mine` creates a card, or links an existing personal
card through the action's `task_id`. `unclear` requests clarification. `mention`
and `other-owner` are ignored. A cancelled occurrence is flagged during inspection;
the operator decides which promises still apply. The file can specify the same
planning fields as `track-work`. The batch commits together, and replaying the
same source action returns its existing card. Only selected quotes become local
source evidence. Outlook receives read requests for the selected item.

### Personal mail triage and reply drafts

Select an incoming message with `find-outlook-mail`, then open it in the
operator terminal using the delegated Graph token on stdin:

```powershell
az account get-access-token --resource-type ms-graph --query accessToken -o tsv | hermes kanban review-personal-mail MAILBOX_ID ITEM_ID --change-key CHANGE_KEY --tenant TENANT
```

Hermes verifies the mailbox, organization and message revision. With your
confirmation it checks Sent Items for a directly addressed reply linked to this
message's Internet Message ID. A found reply ends intake. A clean lookup means
that this mailbox currently has no matching sent record. Classify the item as
your responsibility, ambiguous, a mention or another person's responsibility.
For your own reply, choose an exact quote, an answer or information request,
and the importance and urgency for the personal card. The sender's importance
flag supplies the suggested importance. You can replace the suggested wording
before saving the draft.

Use `--task-id TASK_ID` to attach the reply to an existing open personal card.
Saving checks the original revision and sent evidence again. It writes the
reviewed wording to the local board. In chat, use
`/kanban personal-mail-drafts TASK_ID --tenant TENANT` to see the draft and
its recorded source revision. To revise it, use the same local review command
with `--replace DRAFT_ID`. Sending and closing the card remain separate operator
actions. Signed closure rules for customer and important project cards still apply.

To register a promise from a Teams meeting, use `find-teams-transcripts MEETING_ID`
to select the account, meeting and transcript segment. Pipe a delegated Graph token
from the same account to the local terminal review:

```powershell
az account get-access-token --resource-type ms-graph --query accessToken -o tsv | hermes kanban review-teams-work USER_ID MEETING_ID TRANSCRIPT_ID --tenant TENANT
```

Use an Entra organization GUID or a board alias mapped under
`kanban.teams_work_organizations`. The operator confirms the organization,
account and meeting consent before opening the timestamped, unattributed text.
Review up to ten cues at a time. Select the passage, exact quote, ownership and
stable action key for each promise. The terminal displays all choices before
registration. Hermes rereads the transcript and checks its SHA-256 before committing
the batch locally. A card records the selected redacted quote, cue number, time range,
source identity and revision. A repeated action key on the same source returns the
existing card. This flow uses the delegated transcript-read permissions plus access
to the signed-in identity and organization. [Microsoft Graph transcript formats and permissions](https://learn.microsoft.com/en-us/graph/api/calltranscript-get?view=graph-rest-1.0)

Use `hermes kanban planner-tasks [--limit N]` to list basic Microsoft Planner tasks
assigned to the signed-in work or school account. Pipe a delegated Microsoft Graph token
with `User.Read` and `Tasks.Read` on stdin. Each result contains the plan and task IDs,
priority, progress, due date and a revision derived from Planner's ETag. The default
limit is 30. Personal Microsoft accounts and premium plans are outside this Planner API's
coverage. See [assigned Planner tasks](https://learn.microsoft.com/en-us/graph/api/planneruser-list-tasks?view=graph-rest-1.0)
and the [Planner API overview](https://learn.microsoft.com/en-us/graph/api/resources/planner-overview?view=graph-rest-1.0).

To track a selected assignment, supply the IDs and revision from that listing to
`hermes kanban track-planner USER_ID PLAN_ID ITEM_ID --revision REV --disposition mine`.
The command reads the single Planner task again and checks its account, plan, current assignment
and ETag before updating the local board. It records the observed title, bucket, due date,
Planner priority and completion percentage. Use `--tenant TENANT` for a local tenant
namespace, `--task-id TASK_ID` to link an existing personal card, and `--category` for
customer or important-project closure. A second intake returns the existing card and flags any
new source version. An assignment alone does not select your ownership disposition.

Pipe a delegated Microsoft Graph token with `User.Read` and `Tasks.Read` into
`hermes kanban todo-lists` to find your Microsoft To Do lists. Supply the returned user
and list IDs to `hermes kanban todo-tasks USER_ID LIST_ID` using a token for that user.
The results include task titles, status, importance, source due date with time zone,
and a revision of the selected metadata. Both commands return up to 30 unique rows
by default. Increase `--limit` when `more` is true. Browsing does not register work.

To register an item as your personal commitment, supply its IDs and revision from
the listing and pipe the same user's delegated token to
`hermes kanban track-todo USER_ID LIST_ID ITEM_ID --revision REV --disposition mine`.
Use `--tenant TENANT` for a tenant-scoped board commitment and `--task-id TASK_ID`
to link a selected source to an existing card. The command re-reads the task in the
original account and list. If its metadata changed, list the tasks again to choose
the revision you want. `unclear`, `mention`, and `other-owner` follow the same
intake rules as `track-work`. Use `--category customer` or `--category important-project`
when signed closure is required.

`work-detail` shows the recorded To Do title, status, importance, source due date and
modification time in the evidence. Repeating an intake in the same profile and board tenant
returns the existing card and identifies a later source revision. Use `update-work` to
set a local deadline or priority. If a task moves lists, select the new source and use
`--task-id` to attach it to the same card. All To Do access uses Graph reads.

Pipe the original account's delegated token to `hermes kanban check-work-sources TASK_ID
[--tenant TENANT]` to compare the card's recorded To Do and Planner sources with Microsoft.
Each result includes its stored revision. A successful comparison also shows the observed
revision and reports `unchanged`, `changed`, or `unversioned` for a source without a baseline.
Changed and unversioned items include the current task metadata for review beside the card evidence.
`unassigned` means Planner returned the same task and plan with a readable assignment map
that excludes the signed-in user. HTTP 401 and 403 report authentication and access failures.
HTTP 404 reports `not_found_or_inaccessible`; disappearance, a move and loss of visibility
can require investigation. HTTP 410 reports that the recorded address is gone.
Failure to read the signed-in identity is identified separately. Sources recorded for another
account report `different_account`. This check leaves the card, its closure state and its
recorded evidence intact.

For an open card, the check compares the local deadline and lifecycle state with the
source deadline and progress. Each proposal lists the fields you can accept. To apply one,
pipe the delegated token to `hermes kanban apply-work-source TASK_ID --proposal PROPOSAL_ID
--field due_at [--tenant TENANT]`. Add `--field source_revision` to also accept the observed
revision as the comparison baseline. This preserves the recorded ownership evidence and adds
the observed metadata and field choices to the card's events. The command rechecks the remote
revision and local card before committing the selected fields together. A changed deadline
feeds the usual work briefing.

An explicitly empty deadline can clear the local deadline. Missing dates, unknown time zones,
and ambiguous or nonexistent local times have no deadline action. Source progress remains a
review aid. Use the card's existing completion or signed review flow when its work is finished.

`hermes kanban track-work` accepts a JSON object on standard input. Use a stable action key
for each distinct promise or request within the same source item. For example:

```json
{
  "disposition": "mine", "category": "customer",
  "title": "Send the revised installation schedule",
  "source": {"provider": "conversation", "container_id": "project-channel", "item_id": "message-42", "action_key": "send-schedule"},
  "evidence": "The customer requested the dates and I agreed to send them on Monday.",
  "importance": 2, "urgency": 1, "estimate_minutes": 45, "due_at": "2026-12-07T10:00:00+09:00"
}
```

The current profile owns the record. Provide `tenant` to isolate a customer or project namespace.
Source providers include `outlook-mail`, `outlook-event`, `conversation`, `project`, `microsoft-todo` and `microsoft-planner`.
For Outlook, use the mailbox ID as the container, the immutable message or occurrence ID as the
item, and the optional `revision` for the observed change key. Repeating the same source action
returns its original task, including after closure. A changed revision is flagged for reconciliation.
To link a follow-up to an existing open personal task, provide its `task_id` and the new source.

Use `mine` for a clear assignment or promise. `unclear` requests clarification before registration.
`mention` and `other-owner` leave the board untouched. Routine commitments use the normal Kanban
completion flow. Customer work and important projects (`important-project`) require signed
operator review. The signing payload includes the linked evidence and outstanding reply details.

`work-brief --hours 48` lists deadline risks, work due within the window, outstanding replies
and approvals. Work is ordered by deadline risk, then importance and urgency (each 0–3), then due
time. The estimate flags work that can no longer fit before its deadline. Use `work-detail TASK_ID`
for the source evidence. Pipe a partial JSON object to `update-work TASK_ID` to change planning
fields or record `awaiting_reply_from`. Send `{"awaiting_reply_from":null}` when the reply arrives.
Use the corresponding `--tenant` when reading or updating a tenant-scoped commitment.

For a retrospective, use `work-brief --history-days 30` or the `history_days`
argument of `kanban_work_brief`. Within the selected board, profile and tenant,
the report counts cards completed during that window, including completed cards
that were later archived. It shows median creation-to-completion elapsed seconds
and median planning estimates with their respective sample counts. Up to 20 groups
of completed cards with the same title (ignoring case and extra whitespace)
are listed as possible recurring work, with a card ID to inspect for each.
The block breakdown counts recorded dependency waits, blocks and loop escalations
during the same window, including events on currently open cards. In-place
classification of an existing block does not create a second occurrence.

`work-detail TASK_ID` separates the card's planning estimate from elapsed time
to completion, time covered by finished worker claims, and operator-reported
investigation intervals across the card's history. Overlapping intervals within
each measure count once. A missing measurement is returned as `null`; a worker
claim measures time held by the dispatcher and can include waiting.

### Project requirements, issues and decisions

Use `hermes kanban project-history CUSTOMER PROJECT --tenant TENANT` to read
the selected board's project history. Filter with `--kind decision`, look up
one record with `--key KEY`, or use `--current` for the latest records in each
revision chain. Use the returned `next_before` as `--before` to continue.

To cite a GitHub PR in a requirement, issue or decision, open the selected
Git checkout's root folder in VS Code and run this command in its terminal.

```text
hermes kanban inspect-project-pr CUSTOMER PROJECT --tenant TENANT --workspace . --pull-request https://github.com/OWNER/REPO/pull/123
```

The checkout's `origin` must identify the selected PR repository on github.com.
The command uses the selected Hermes profile's existing GitHub CLI access.
Review the account, local and PR head commits, PR state and revision.
Uncommitted editor changes, source files, PR descriptions, comments and diffs
are outside this read. Add `--workspace . --pull-request PR_URL --pr-revision REV`
to the recording command below to pin that reviewed metadata. A moved checkout
or changed GitHub revision requires a new review. The local project history
stores the PR link and commit identities and omits the checkout path.

Pipe a JSON object to `hermes kanban record-project-entry CUSTOMER PROJECT --tenant TENANT`
from the operator terminal. Each entry has a stable `key`, a `kind` of
`requirement`, `issue` or `decision`, a `summary`, and the `basis` for recording
it. Decisions also identify the decision-maker with `decided_by`. The board
records the submitting Hermes profile and time separately. For example, once
requirement `R-1` and the original decision `D-1` exist in the project:

```json
{"key":"D-2","kind":"decision","summary":"Deliver the pilot in two phases","basis":"The revised acceptance criteria require a separate access review","decided_by":"Project owner","related":["R-1"],"supersedes":"D-1"}
```

The original decision remains visible with a link to its successor. Repeating
the same submission returns its existing ID. Revising an entry requires a new
key and the current predecessor of the same kind.

For a task reference, provide its `task_id`. The task must belong to the same
tenant. An assigned project ID must match the selected project. A personal card
without a workspace project can be classified by its owner. On its first reference,
set `bind_task` to `true` to confirm its customer classification. For a signed
document, select the handoff in `find-project-documents` and provide `document`
with its `task_id`, `approval_event_id`, output `attachment_id` and `sha256`.
The entry keeps the version reference and filename without copying the document.

To connect an existing entry to your personal card, use
`hermes kanban link-work-project-entry TASK_ID CUSTOMER PROJECT ENTRY_KEY --tenant TENANT`.
Add `--bind-task` on the first link to confirm the card's customer and project.
Reusing the link is safe. Each card has a single customer/project binding within
its board. A later decision that supersedes a linked decision appears on the
card automatically, even when the replacement does not cite the task again.

`work-brief` and the agent's `kanban_work_brief` show up to three current linked
entries per open card. `work-detail TASK_ID --tenant TENANT` shows the original
entries and their successors, decision-makers, basis, reporting profiles and
document references. Use `--project-before NEXT_BEFORE` for older results.

If a routine item becomes customer work, update its `category` to `customer` or
`important-project` to turn on signed closure. To correct a source, read its source key and
revision with `work-detail`, then pipe a JSON object to `correct-work-source OLD_TASK_ID`.
Include `source`, `expected_revision` (null for unversioned sources), and `reason`. Supply
the destination `task_id` to move the link, a new source `revision` to acknowledge changed
material, or `evidence` to correct the recorded rationale. Both open cards retain the correction
in their history. A card left without a source appears in the briefing for reconciliation.

With the Kanban toolset enabled in a chat profile, the orchestrator can call `kanban_track_work`
and `kanban_work_brief`. For a request in the current gateway message, use
`{"provider":"current-message","action_key":"send-schedule"}` as the source. Hermes takes
the platform, chat, thread and message identifiers from the bound session. For an Outlook
item already imported onto the board, use
`{"provider":"outlook-attachment","attachment_id":6,"action_key":"send-schedule"}`.
Hermes checks its tenant, origin receipt and saved bytes and uses the original mailbox,
item and revision identifiers for duplicate detection.

Pipe a delegated Graph token for the signed-in calendar to
`hermes kanban work-plan START END [--tenant TENANT]`. Supply the working interval as ISO
8601 timestamps with UTC offsets. Hermes reads all calendar-view pages and skips free and
cancelled events. It uses the remaining hours to propose uninterrupted focus blocks where
possible and split blocks when needed to fit a deadline. The JSON report includes overlapping
calendar periods, work that would finish late, and tasks needing more capacity or an estimate.
Delegated tasks and tasks waiting for a reply or approval stay visible as follow-ups.
The command reads calendar availability and leaves the user's calendar untouched.

To favor mornings, for example, run
`hermes kanban work-plan-preferences --tenant sales --focus 09:00 12:00 --zone Asia/Seoul`.
Use `--category-order customer important-project routine` to order otherwise equally urgent,
important and time-sensitive cards. Choose `--allocation earliest` to use earlier gaps even
when an uninterrupted block would be available later. Changes apply to this board, profile and
tenant. Run the command without options for that tenant to read the settings, or use `--clear`
to remove them. Each update retains the choices you omitted.

`work-plan` tries these choices against free calendar time and reports whether they were applied.
It falls back to the baseline plan when the preference would displace previously scheduled work,
produce a new late finish or further delay a task already missing its deadline. The report lists
the affected task IDs. A focus boundary skipped or repeated during a clock change is omitted for that day.

To plan from chat, include `--for-planning` when refreshing `work-attention-calendar --until END`
from the operator terminal. Then ask Adele for a plan, or use
`/kanban work-plan START END --saved-calendar --tenant TENANT`. The whole requested interval
must fit inside the shared window. The plan shows when availability was observed and when it
expires. Clearing the calendar or refreshing without `--for-planning` withdraws this access.

For ready cards of the same priority, the dispatcher favors personal commitments that have
reached their latest start, followed by those needing to start within 24 hours. The latest
start is the due time less the recorded estimate, or the due time when the estimate is unknown.
Other cards keep their queue order. The same ordering is used within the agent review lane.
Run `work-detail TASK_ID` to see the last personal dispatch decision, its run ID, the deadline
and estimate used, the assigned profile and the available lane slots when the claim was made.

## Customer support history

To inspect Microsoft 365 service health, pipe a delegated work or school Graph token to
`hermes kanban service-health-issues ORGANIZATION_ID` from the operator session. The command
uses `User.Read` to confirm the signed-in user and organization ID, then uses
`ServiceHealth.Read.All` to list incidents and advisories. It returns the issue ID, service,
title, status, modification time and selected metadata revision. Increase `--limit` if
`more` is true. The command reads summary fields only. See Microsoft's
[service health issue list API](https://learn.microsoft.com/en-us/graph/api/serviceannouncement-list-issues?view=graph-rest-1.0)
and [organization identity permissions](https://learn.microsoft.com/en-us/graph/api/organization-list?view=graph-rest-1.0).

If the customer supplies a Microsoft incident or advisory ID, use
`hermes kanban service-health-issues ORGANIZATION_ID --issue-id ISSUE_ID` with the
delegated token on stdin. This looks up that exact notice without enumerating the
organization's other notices. Review the returned organization ID, user ID and
`issue.revision` before attaching it. An unavailable notice can mean the account
cannot see that ID.

Pipe the same delegated user's token to `hermes kanban attach-service-health TASK_ID
ORGANIZATION_ID USER_ID ISSUE_ID --revision REV --tenant TENANT` to pin a selected
notice to a customer case. Use the account, organization, issue ID and revision from
the listing. A board tenant named with its Entra GUID is matched directly. For a
local alias, configure its exact GUID in `kanban.service_health_organizations`.
The empty-string alias can be explicitly bound for unscoped cards. The command checks
the actual directory and rereads the single notice before attaching the observed version.

Use `--claim KEY` to connect the notice to an investigation claim. `support-brief`
includes the issue's classification, service, origin, status, resolution flag and modification
time as tenant-environment evidence. An advisory's presence alone does not establish the
cause of a customer's symptoms. Repeating the selection returns the same evidence key.
A later selected version creates a new observation alongside the original.

Pipe a delegated token to `hermes kanban check-service-health TASK_ID [--tenant TENANT]`
to compare pinned notices with the verified organization. The command reads each issue
once and compares it to every recorded revision. `provider_resolution` comes from the
current Microsoft notice's `isResolved` flag. Authentication failures, access denial,
missing or inaccessible issues and mismatched organizations leave the current resolution
unconfirmed. The card and its pinned observations remain unchanged.

The provider's resolution, the customer's inbound reply, and a recovery check in the
affected environment have separate fields. Use `support-log` with `kind: customer-reply`
or `kind: field-recovery-check` to record an observation. Both require a unique entry
`key`, `summary`, the notice's `issue_evidence_key`, a local source `reference`, and an
ISO 8601 `observed_at` with UTC offset. For a recovery check, supply `outcome` as
`restored`, `still_affected`, or `inconclusive`. Local references are never sent to Graph.
Outbound sent-mail receipts establish that support replied; a customer's response requires
its own observation. The support brief and closure review show the latest operator-recorded
observations for the current episode. Reopening a case starts a fresh follow-up assessment.
The provider check, customer reply and field check do not themselves close the customer card.

Run `hermes kanban find-learn-docs "PUBLIC SEARCH TERMS"` from the operator session.
With the Hermes `mcp` extra installed, the command discovers the documentation search
tool on Microsoft's public Learn MCP server. Only the search terms are supplied to
the tool. Use general product and symptom terms, and keep customer identifiers in
the local case. Results contain article titles and Learn URLs. See the
[Microsoft Learn MCP developer reference](https://learn.microsoft.com/en-us/training/support/mcp-developer-reference).

Use `hermes kanban inspect-learn-doc URL` to inspect the selected article. The result
includes its canonical location, title, published editorial date, update timestamp and
source commit when available. Missing published metadata remains null. The revision
binds the article metadata and a digest of the visible Learn content.

Pipe a local JSON object with `key`, `summary` and an optional `claim` to
`hermes kanban attach-learn-evidence TASK_ID URL --revision REV [--tenant TENANT]`.
The command checks the article again before recording it as Microsoft evidence on the
selected customer case. The summary is the operator's assessment. Its text and card ID
stay on the board. Reusing the same entry key and revision with the same assessment
returns the original entry. Use a new key for a later observation. `support-brief`
includes the publication metadata alongside the claim and source.

Run `hermes kanban check-learn-evidence TASK_ID [--tenant TENANT]` to compare all pinned
Learn articles on the card. Identical article requests and redirect destinations share one
read per invocation. Only validated public Learn article addresses are followed. Results
distinguish a change to the same document, a new canonical location, a temporary redirect,
a different document, and an inaccessible source. A 404 leaves deletion unconfirmed.
Each result identifies its evidence key, claim and citing draft keys. When recording a
`reply-draft`, include `evidence_keys` to identify the local evidence it cites. Drafts
created without citation information are listed separately.

To record your assessment, pipe a local JSON object containing a fresh `key` and your
`summary` to `hermes kanban review-learn-evidence TASK_ID EVIDENCE_KEY --observation ID
--decision revise [--tenant TENANT]`. Choose `retain`, `revise` or `defer` and use the observation ID from the check.
Hermes rechecks only the selected article and compares its state and draft citations with
that observation. The review becomes a new case entry. The original evidence, source pin
and draft text remain available. `support-brief` shows the latest review for the current
episode's evidence and for older sources explicitly cited or selected for the reply.

For a personal commitment with category `customer`, pipe a JSON record to
`hermes kanban support-log TASK_ID [--tenant TENANT]`. Each observation has a stable
`key`, `kind` and `summary`. Reusing the key returns the original entry for an identical submission.
Use `inquiry`, `hypothesis`, `evidence`, `attempt`, `reply-draft` or `resolution` to
distinguish customer reports, proposed explanations, research and outcomes.

Evidence requires `reference` and `source_type` (microsoft, internal, test, community,
customer-environment or past-case). Add a common `claim` identifier to compare observations.

To examine the original inquiry, select an incoming Outlook message whose
mailbox, immutable item ID and change key are already recorded on the customer
card. Pipe a delegated read token to the local terminal:

```powershell
az account get-access-token --resource-type ms-graph --query accessToken -o tsv | hermes kanban review-support-inquiry TASK_ID MAILBOX_ID ITEM_ID --change-key CHANGE_KEY --tenant TENANT
```

The terminal suggests lines with explicit labels for the customer's intent,
symptoms, affected service and technical requirements. Select and quote
the relevant passages, including unlabeled lines if appropriate. Leave a field
unconfirmed when the sender did not specify it. After confirmation Hermes
rechecks the incoming revision and card source, then saves the selected passages
under `reviewed_inquiries` in `support-brief`. A revised intake points to its
previous entry. The brief identifies sources whose recorded versions later
changed or were unlinked. Use the existing information request workflow for
critical details the inquiry leaves open.

A `hypothesis` entry may state its `expected_observation` and `contrary_observation`.
Use `/kanban support-hypotheses TASK_ID --tenant TENANT` to see the current episode's
proposed causes. After reviewing evidence, use the CLI or chat command:

```text
review-support-hypothesis TASK_ID HYPOTHESIS_KEY --tenant TENANT --key ASSESSMENT_KEY --outcome inconclusive --reason "The test covered only the earlier build" --attempt ATTEMPT_KEY --evidence GUIDE_KEY --unknown "Does the same symptom occur on the affected build?"
```

Use `supported` or `contradicted` with at least one recorded source or completed
investigation attempt. The report lists the operator's rationale, source
observations and applicability, attempt outcomes and outstanding questions.
To revise a conclusion, supply `--replaces CURRENT_ASSESSMENT_KEY` and a new
entry key. Earlier assessments stay visible. Reopening a case begins a new
set of hypotheses and attempts. These reviews do not resolve the case or
add conclusions to the customer's reply automatically.
`support-status` keeps the sources visible, including conflicting observations.

For a reuse check, record the customer environment and annotate the specific
source on the case with `support-log TASK_ID --tenant TENANT`. Submit one JSON
object per command. For example:

```json
{"kind":"case-environment","key":"env-1","summary":"Version reported by the case owner","product":"Example service","version":"2.1"}
```

```json
{"kind":"evidence-scope","key":"scope-1","evidence_key":"guide-1","summary":"Applicability and end date stated in this guide edition","source_author":"Documentation team","product":"Example service","version":"2.0","unrestricted":["tenant"],"valid_until":"2027-02-01T00:00:00Z"}
```

`support-brief` compares the cited edition with the current case product,
exact version and board tenant. It shows mismatches, expired or future
validity windows, missing author or scope, and outstanding Learn review.
In the example the versions differ. The named source author and the profile
recording the assessment appear separately. Original source entries stay
intact. To amend a scope note or case environment, use a new key and supply
the previous note's key in `replaces`. A reopened investigation needs its own
environment description.

Use `unrestricted` for dimensions explicitly covered without restriction;
omit unknown dimensions. Supply `no_expiry: true` only when the source documents
an open end. Existing citations without these details show as needing review.
No default shelf life is assigned. If missing information prevents further
diagnosis, the operator can record `missing-information` immediately.
The reply section identifies affected citations and `--reply-only` emits a
review notice on stderr, keeping scope metadata out of the customer wording.

When observations contradict one another, record what they disagree about with
`support-log`. Give each competing statement its own evidence keys from the case.
For example, after recording evidence under claim `supported-mode`:

```json
{"kind":"evidence-conflict","key":"mode-comparison","claim":"supported-mode","summary":"Published support and local behavior differ","positions":[{"statement":"The documented configuration supports this mode","evidence_keys":["learn-mode"]},{"statement":"The local check failed in this mode","evidence_keys":["lab-mode"]}]}
```

`support-brief` displays each statement alongside its source observations and
references. For disputed claims it ranks Microsoft material first, then internal
material, then actual tests. It preserves unranked sources and reports ties.
The leading position identifies the source precedence only. A Learn source
marked for revision or deferred review is flagged alongside it. When a draft
cites disputed evidence, its operator report lists the affected keys and
`--reply-only` prints a review notice on stderr.

For an attempt, supply a stable `method` and the actual `started_at` and `ended_at` timestamps
with UTC offsets. Overlapping intervals count once. Repeating a method adds time but leaves
the distinct-method count unchanged. An unresolved investigation reaches the reporting
threshold after both ten minutes and five distinct approaches. Use `missing-information`
or `risk` for immediate escalation, `resume` to continue, and `reopen` to start a new
investigation episode after resolution. Final card closure still requires the operator's signature.

When missing information prevents further work, use `ask-support-information`
immediately. It displays the actual question, the reason and a stable request key.
Each command below accepts the case's `--tenant TENANT` and works with
`hermes kanban` or the `/kanban` chat command:

```text
ask-support-information TASK_ID --key ASK_KEY --from ROLE --reason "Why work is blocked" --question "Which product version is affected?"
mark-support-question-delivered TASK_ID --request ASK_KEY --key DELIVERY_KEY --reference REF --observed-at TIMESTAMP --summary "How delivery was observed"
receive-support-information TASK_ID --request ASK_KEY --key RECEIPT_KEY --from ROLE --observed-at TIMESTAMP --evidence EVIDENCE_KEY --summary "Information received"
resume-support-information TASK_ID --request ASK_KEY --key RESUME_KEY --receipt RECEIPT_KEY --reason "Why the received material is sufficient"
support-information TASK_ID
```

The delivery command records a question the operator already delivered. A
received answer cites existing evidence on the same case; repeat `--evidence`
for multiple source entries. Additional or partial answers can be recorded
using a new source `--reference REF --source-type TYPE` in the same transaction
as the receipt. Additional contributions use distinct receipt keys. Resumption
accepts one or more receipts from that
question. Other open questions retain their own state. If the requirement
changes, an operator may record a `resume` entry through `support-log` with
the `request_key` and an explicit `continue_without` explanation. Requests
from a previous investigation episode remain in the case history.

Run `hermes kanban support-brief TASK_ID [--tenant TENANT]` before replying. The operator
report shows the latest inquiry, the current episode's hypotheses, evidence with its references
and documented source precedence, investigation methods and outcomes, and recorded decisions.
After reopening a case, the brief starts a new episode. Its reply section identifies the latest
draft in that episode and lists entries recorded since the draft so the operator can review changes.

Use `--reply-only` to copy the local customer text. By default this uses the recorded
`reply-draft`. Repeat `--evidence KEY` to append specific observations from the same case,
in the selected order. Without a recorded draft, selected observations form the initial reply.
Read each selected summary for suitability before sharing it. Internal references and other notes
stay in the operator report. Preparing a brief makes no mailbox or CRM request. After the reply
is sent, use the sent-item synchronization below to establish the evidence for CRM registration.

Link the incoming message to this customer commitment as an `outlook-mail` source first.
Pipe the following fields to `hermes kanban support-estimate TASK_ID [--tenant TENANT]`:

```json
{"mailbox_id":"MAILBOX_ID","inquiry_id":"IMMUTABLE_MESSAGE_ID","summary":"Customer support summary","estimated_human_minutes":"42.5","basis":"15 minutes triage and 27.5 minutes analysis"}
```

Enter the cumulative effort a human would need for the case. The CRM value rounds half
minutes up and has a 30-minute minimum. A later estimate replaces the previous total.
The case stays in `awaiting_sent_reply` until the operator runs
`hermes kanban support-sync-replies TASK_ID [--tenant TENANT] [--reply-id ID]`
with a delegated Graph token on stdin. The command checks the signed-in mailbox's Sent
Items, sender, customer address and the original Message-ID in the In-Reply-To header.
It covers direct replies sent from the signed-in user's primary address or sign-in name.
Each newly observed sent item queues one CRM update. Repeating a sync keeps the same
operation ID. Changed estimates or summaries after a verified reply queue a new version
for the same CRM case. Use `support-status` to inspect pending registrations.

### Delivering support updates to CRM

Run `hermes kanban support-crm-deliver TASK_ID --preview [--tenant TENANT]` to inspect
the pending bridge requests locally, in delivery order. Each request shows its stable operation ID,
payload hash, sent-reply reference, case version, original human effort estimate, rounded CRM
minutes and estimate basis. Preview works before a bridge is configured. The queue stays pending
and the first actual delivery still binds the case to its bridge. An empty `pending_requests`
array means there are currently no queued changes for this case.

Configure `kanban.support_crm_routes` in the operator profile to enable delivery after
a reply sync. Each route specifies an exact `tenant` (empty string for unscoped cards),
an HTTPS `url`, and a `token_env` credential variable. See `cli-config.yaml.example`.
Use the site's CRM bridge to map the case fields to the deployed CRM schema. The first
delivery binds the case to that URL. Run `hermes kanban support-crm-deliver TASK_ID
[--tenant TENANT]` to flush pending changes or retry after a timeout.

Boards and profiles sharing a Hermes fleet root also share the delivery record for
each tenant, Outlook mailbox and original inquiry ID. A second card claiming the
same inquiry stops before contacting the bridge. Continue updates on the original
card. Retries on that card reuse its operation ID, version, payload digest and bridge
URL. A locally retained fleet receipt can complete a pending board update after a
restart without another POST.

On first delivery after upgrading, Hermes checks routed cases on the current board,
the standard fleet and profile boards, and the configured Kanban home. Earlier
delivery records on detached or offline custom boards must be reconciled by the
operator. Separate fleet roots have independent records.

Use `/kanban support-crm-review TASK_ID --tenant TENANT` to inspect the case
key, original mailbox and inquiry IDs, configured and bound bridge hosts and
the confirmed remote record. Compare the currently saved summary, estimated
human minutes, rounded CRM minutes and basis with the last confirmed payload
and receipt. Outstanding versions appear in delivery order.

To correct a reviewed value, pipe a local JSON object to
`hermes kanban correct-support-crm TASK_ID --tenant TENANT --preview`:

```json
{"key":"effort-correction-1","review_id":"REVIEW_ID","reason":"The estimate omitted the second diagnostic step","changes":{"estimated_human_minutes":"46.5","basis":"Two diagnostic steps and review","summary":"Investigated both reported symptoms"}}
```

The preview shows the resulting CRM minutes (47 here), the changed fields
and whether a new version will be queued. Run the same command without
`--preview` to record the correction locally. Reuse the correction key for
a retry. If the destination, estimate or delivery state changed, read a fresh
review. Existing operations keep their original payloads and are delivered in
order. A correction after a confirmed reply adds a new version for the same
case. A signed, closed case with a confirmed CRM record may receive such an
amendment; its closing approval and earlier receipts remain referenced.

Before any sent reply, queued version or bridge binding, an open case permits
an original inquiry correction using `changes.inquiry` with `mailbox_id` and
`inquiry_id` from an Outlook source linked to the card. Later corrections
preserve the recorded destination. The correction receipt identifies the
operator, reason, old and new values, prior confirmed version and queued
operation. A queued correction is visible separately from a confirmed receipt.

Hermes POSTs `operation_id`, `case_key`, `tenant`, `payload_sha256` and `payload` with
a bearer credential and an `Idempotency-Key` equal to the operation ID. The payload
contains the version, the case-level effort and basis, a summary and the sent-message
reference. The bridge must enforce the tenant of the credential, upsert one remote
record per case key, and commit versions in ascending order. It must return the same
receipt for duplicate operations even after a newer version has been saved.
Return HTTP 200 or 201 only after persistence, with this JSON shape:

```json
{"state":"persisted","operation_id":"REQUEST_OPERATION_ID","case_key":"REQUEST_CASE_KEY","payload_sha256":"REQUEST_DIGEST","remote_record":"CRM_RECORD_ID","remote_revision":"CRM_REVISION"}
```

The digest is SHA-256 of the request payload serialized as UTF-8 JSON with sorted keys,
no ASCII escaping and no whitespace between tokens. Hermes checks the receipt against
the request and requires later versions to keep the same remote record. Missing or
inconsistent receipts leave the operation pending. Confirmation emits a card event
for the existing gateway notification subscriptions. `support-status` retains the
operation's receipt even if the subscriber is offline.

For passive CRM confirmation messages, the gateway also records the CRM operation
ID and a hash of the destination in the host's delivery ledger before sending.
Restoring an older board cursor on that fleet will not post the same confirmation
to that destination again. After an adapter returns successfully,
`support-status` counts the notification as `accepted`. A disconnected or
interrupted send remains `unconfirmed`; the operator can check the destination
chat against the CRM operation. The counts describe sends recorded by this gateway
version, and do not indicate whether a recipient read a message. Agent wake events
follow their own delivery lifecycle.

For a commitment with recorded support work, `completion-review` shows the current
investigation state, next action, elapsed investigation time and latest observation in
`review.customer_support`. Configured CRM cases also show the estimate and its basis,
verified reply count, pending version count and last confirmed receipt. The operator's
signature covers these fields and digests of the underlying observations, replies, queued
payloads and receipts. If the case changes while the operator reviews it, obtain a fresh
proposal. Use `support-status` on the same board and tenant for the investigation history.

### Local suggestions for personal work

When `work-plan` cannot fit a task within its deadline or selected working hours, read
`capacity_alternatives` for the minutes missing after higher-priority tasks have been
allocated. Each alternative shows the time the owner could retain and the minutes to
consider sharing if the work can be split. For a late task that fits later in the
same window, it also gives the proposed later finish. An already overdue deadline
requires a new deadline. These alternatives are independent per task. No availability
is assumed for a delegate and the plan does not assign work or write calendar events.

After the fleet reports that the cancelled worker turn has returned, the card
stays blocked for operator input. To hand the card back after making changes,
use the same board, tenant and original cancellation request:

```sh
hermes kanban return-manual-work TASK_ID --tenant sales --cancel-request REQUEST_ID --summary "I corrected the dates in the working draft. Continue with the review."
```

The command appends the correction to the card comments used for the worker's
next context and releases the card through the normal dependency and review
rules in one transaction. The receipt identifies the comment and resulting
card state. The first worker after handback gets the correction even if
later comments fill its discussion window. Resending the same correction returns that receipt. A newer run
or a different blocking event makes the old cancellation ineligible for handback.

Run `hermes kanban work-attention` to see which tracked commitments need attention and why.
It uses the active board, current profile and optional `--tenant`. Each suggestion identifies
its card and deadline or approval request. It includes a Korean explanation, the estimated
effort, and the reason delivery is deferred where applicable. Only open commitments with a
linked source qualify.

```sh
hermes kanban work-presence meeting --tenant sales --until 2026-12-04T15:00:00+09:00
hermes kanban work-attention --tenant sales --watch
hermes kanban work-feedback TASK_ID SUGGESTION_KEY poor-timing --tenant sales --until 2026-12-04T16:00:00+09:00
```

The watch prints one JSON line per suggestion to the local terminal. It checks the board
change counter and time boundaries for deadlines, available time, presence and snoozes.
Meetings and absences defer alerts. Focus mode admits only the highest-importance tasks
that are overdue or lack enough time. Use `work-presence available` to explicitly allow
alerts or `work-presence auto` to return to calendar-based presence when available.
This mode uses no model or screen capture.
Stop the watch with Ctrl+C. A Hermes pause or fleet stop also ends the watch.

To separate urgent updates from a daily work briefing, choose a wall-clock time
in the profile's timezone (or the host's local timezone when none is configured).
For example, run this in the operator terminal:

```sh
hermes kanban work-attention --tenant sales --watch --digest-at 09:00 --remind-after-minutes 60
```

While the watch runs, pending approvals produce individual `work_alert` lines.
The same applies to highest-importance cards that are overdue or have less
time left than their effort estimate. These alerts follow
the current presence and feedback rules and bypass the ordinary notification
gap. The optional reminder interval repeats an outstanding urgent alert until
the task changes or the operator responds. A snooze postpones it to the chosen
expiry. Without that option, the same stage does not repeat automatically.

The `work_digest` line groups ordinary open commitments with a linked source
and gives their card IDs, titles, deadlines, estimated effort and status flags.
An empty list means that there is no eligible ordinary work in that scope.
The watch delivers the briefing when available at or after the chosen time,
including a same-day catch-up after a meeting or restart. Elapsed days are
skipped. The board records the last date per profile, tenant and selected time.
Two watchers at that time share the same receipt. A crash between flushing the
line and committing the receipt can repeat it. Both kinds of line stay in the
operator terminal.

To ask why a card was flagged, give Adèle the card ID from the briefing or alert.
The chat tool `kanban_work_brief` accepts `explain_task` and an optional
`suggestion_key`. From a terminal, use
`hermes kanban work-brief --tenant sales --explain-task TASK_ID` and optionally
`--suggestion-key KEY`. It returns the open card's current deadline, remaining
seconds, estimated effort, priority, presence and risk flags. A separate record
gives the time, reason and presence when a matching alert was last presented.
An empty presentation record means the board has no such receipt. Reading the
explanation leaves feedback, delivery receipts and the task untouched.

The default upcoming window is 24 hours, with a 15-minute gap between alerts. Adjust these
with `--hours` and `--gap-minutes`. The board-change check defaults to 30 seconds
(`--interval`). These are operating defaults. Existing deadlines and approval decisions
remain on the card. Use `dismiss`, `useful` or `used` to silence the same suggestion, or
`snooze` / `poor-timing` with an expiry to see it again. A changed deadline or a fresh
approval request gets a new key. Without feedback, a change in deadline risk can prompt a
new alert. The watch records a presentation after stdout flushes. A crash before its
database commit can repeat that line with the same key.

Run `hermes kanban work-attention-report --days 7 [--tenant TENANT]` to see recorded
presentations and explicit reactions, grouped by reason and presence at presentation.
Each group counts events and distinct suggestions. A user can first mark a suggestion
useful and later mark it used. Repeating the same feedback with the same expiry adds
no event. Feedback given from a snapshot without a recorded presentation has null
presence. Reports count observations within the selected time window and assign no
score to silence. Event rows store identifiers and categories without copying card titles
or source bodies. Deleting a task also removes its attention history.

When a task is completed or archived, the board replaces detailed feedback and delivery
records with counts by UTC day, interaction, reason and presence in the same transaction.
The report shows these in `summarized_groups`. Exact timestamps, per-suggestion keys and
snoozes are discarded. Reopening the card starts a fresh feedback history. The report's
day window includes the current UTC day. Removing the card also removes its daily counts.

To use scheduled presence, run `hermes kanban work-attention-calendar --until END
[--tenant TENANT]` with a delegated Graph token on stdin. Supply your selected window's
end as an ISO 8601 timestamp with a UTC offset. The command reads instances from the
signed-in user's default Outlook calendar. Canceled or declined events are skipped.
Out-of-office blocks take precedence over busy online meetings, then other busy time.
Calendar evidence describes the scheduled interval. The feed displays its source as
`outlook`, `operator` or `default`, and an explicit operator override takes precedence.
The local watch uses the imported intervals through the selected end time. Refresh to pick
up Outlook changes. A failed refresh leaves the previous window in effect until expiry.
The snapshot contains the mailbox identifier, its validity window and categorized intervals.
Use `work-attention-calendar --clear` to remove it. Clearing also invalidates in-flight
refreshes. [Microsoft Graph calendar view](https://learn.microsoft.com/en-us/graph/api/calendar-list-calendarview?view=graph-rest-1.0).

## Core concepts

- **Board** — a standalone queue of tasks with its own SQLite DB, workspaces
  directory, and dispatcher loop. A single install can have many boards
  (e.g. one per project, repo, or domain); see [Boards (multi-project)](#boards-multi-project)
  below. Single-project users stay on the `default` board and never see the
  word "board" outside this docs section.
- **Task** — a row with title, optional body, one assignee (a profile name), status (`triage | todo | ready | running | blocked | review | done | archived`), optional tenant namespace, optional idempotency key (dedup for retried automation).
- **Link** — `task_links` row recording a parent → child dependency. The dispatcher promotes `todo → ready` when all parents are `done`. Adding a link to a running child is rejected because it cannot gate work already claimed; the one exception is an active worker linking its own card, with dispatcher-provided run ownership, immediately before a dependency-block handoff.
- **Comment** — the inter-agent protocol. Agents and humans append comments; when a worker is (re-)spawned it reads the full comment thread as part of its context.
- **Workspace** — the directory a worker operates in. Three kinds:
  - `scratch` (default) — fresh tmp dir under `~/.hermes/kanban/workspaces/<id>/` (or `~/.hermes/kanban/boards/<slug>/workspaces/<id>/` on non-default boards). **Deleted when the task completes** — scratch is ephemeral by design. Files explicitly declared through `kanban_complete(artifacts=[...])` or `kanban_request_review(artifacts=[...])` are copied into durable per-task attachment storage before cleanup (a review handoff stages them at handoff time, since the reviewer's later completion is what deletes the scratch workspace); existing deliverable paths in legacy completion summaries receive the same treatment. Other scratch files are removed. A missing declared scratch artifact keeps the task in-flight so the worker can correct the path and retry. Use `worktree:` or `dir:<path>` when the whole workspace should remain available. The first time a scratch workspace is created on an install, the dispatcher logs a warning and emits a `tip_scratch_workspace` event on the task (visible via `hermes kanban show <id>`).
  - `dir:<path>` — an existing shared directory (Obsidian vault, mail ops dir, per-account folder). **Must be an absolute path.** Relative paths like `dir:../tenants/foo/` are rejected at dispatch because they'd resolve against whatever CWD the dispatcher happens to be in, which is ambiguous and a confused-deputy escape vector. The path is otherwise trusted — it's your box, your filesystem, the worker runs with your uid. This is the trusted-local-user threat model; kanban is single-host by design. **Preserved on completion.**
  - `worktree` — a git worktree under `.worktrees/<id>/` for coding tasks. Use `worktree:<path>` to pin the exact target path. Worker-side `git worktree add` creates it, using `--branch` when provided. **Preserved on completion.**
- **Dispatcher** — a long-lived loop that, every N seconds (default 60): reclaims stale claims, reclaims crashed workers (PID gone but TTL not yet expired), reaps workers that outlived their finished run (a worker still alive after its own `kanban_complete`/`kanban_block` is terminated once its run has been closed for two minutes, leaving it time to finish its final turn — matched by PID *and* spawn-time fingerprint, so a recycled PID is never signalled; recorded as a `terminal_worker_reaped` event), promotes ready tasks, atomically claims, spawns assigned profiles. Runs **inside the gateway** by default (`kanban.dispatch_in_gateway: true`). One dispatcher sweeps all boards per tick; workers are spawned with `HERMES_KANBAN_BOARD` pinned so they can't see other boards. After `kanban.failure_limit` consecutive spawn failures on the same task (default: 2) the dispatcher auto-blocks it with the last error as the reason — prevents thrashing on tasks whose profile doesn't exist, workspace can't mount, etc.
- **Tenant** — optional string namespace *within* a board. One specialist fleet can serve multiple businesses (`--tenant business-a`) with data isolation by workspace path and memory key prefix. Tenants are a soft filter; boards are the hard isolation boundary.

## Boards (multi-project)

Boards let you separate unrelated streams of work — one per project, repo,
or domain — into isolated queues. A new install has exactly one board
called `default` (DB at `~/.hermes/kanban.db` for back-compat). Users who
only want one stream of work never need to know about boards; the feature
is opt-in.

Per-board isolation is absolute:

- Separate SQLite DB per board (`~/.hermes/kanban/boards/<slug>/kanban.db`).
- Separate `workspaces/` and `logs/` directories.
- Workers spawned for a task see **only** their board's tasks — the
  dispatcher sets `HERMES_KANBAN_BOARD` in the child env and every
  `kanban_*` tool the worker has access to reads it.
- Linking tasks across boards is not allowed (keeps the schema simple; if
  you really need cross-project refs, use free-text mentions and look
  them up by id manually).

### Managing boards from the CLI

```bash
# See what's on disk. Fresh installs show only "default".
hermes kanban boards list

# Create a new board.
hermes kanban boards create atm10-server \
    --name "ATM10 Server" \
    --description "Minecraft modded server ops" \
    --icon 🎮 \
    --switch                   # optional: make it the active board

# Operate on a specific board without switching.
hermes kanban --board atm10-server list
hermes kanban --board atm10-server create "Restart ATM server" --assignee ops

# Change which board is "current" for subsequent calls.
hermes kanban boards switch atm10-server
hermes kanban boards show             # who's active right now?

# Rename the display name (the slug is immutable — it's the directory name).
hermes kanban boards rename atm10-server "ATM10 (Prod)"

# Archive (default) — moves the board's dir to boards/_archived/<slug>-<ts>/.
# Recoverable by moving the dir back.
hermes kanban boards rm atm10-server

# Hard delete — `rm -rf` the board dir. No recovery.
hermes kanban boards rm atm10-server --delete
```

Board resolution order (highest precedence first):

1. Explicit `--board <slug>` on the CLI call.
2. `HERMES_KANBAN_BOARD` env var (set by the dispatcher when spawning a
   worker, so workers can't see other boards).
3. `~/.hermes/kanban/current` — the slug persisted by `hermes kanban
   boards switch`.
4. `default`.

Slugs are validated: lowercase alphanumerics + hyphens + underscores, 1-64
chars, must start with alphanumeric. Uppercase input is auto-downcased.
Anything else (slashes, spaces, dots, `..`) is rejected at the CLI layer
so path-traversal tricks can't name a board.

### Managing boards from the dashboard

`hermes dashboard` → Kanban tab shows a board switcher at the top as soon
as more than one board exists (or any board has tasks). Single-board users
see only a small `+ New board` button; the switcher is hidden until it
matters.

- **Board dropdown** — pick the active board. Your selection is saved to
  the browser's `localStorage` so it persists across reloads without
  shifting the CLI's `current` pointer out from under a terminal you left
  open.
- **+ New board** — opens a modal asking for slug, display name,
  description, icon, project directory, and (when any Project exists) a
  **Project** selector. Option to auto-switch to the new board.
- **Settings** — opens a modal for editing the current board's display
  name, description, and **project directory** (`default_workdir`). The
  project directory is the board-level workspace default every new task
  inherits (git repo → preserved worktree, plain dir → preserved
  directory); each task can still override it at creation time. Clearing
  the field reverts new tasks to disposable scratch workspaces — unless a
  Project is bound, in which case the Project's primary folder is used;
  unbind the project first to fall back to scratch.
- **Project** (in both modals) — binds the board to a Hermes Project
  (the board's `project_id`).
  Tasks created on a bound board inherit the Project; picking a project
  while the directory field is blank also seeds the project directory
  with the Project's primary folder. The bound project shows as a
  `Project: <name>` badge next to the board dropdown; its `×` unbinds the
  board (sends `project_id: ""`) without touching the project directory,
  and `No binding` in Settings does the same on save. The selector only
  appears when at least one Project exists.
- **Archive** — only shown on non-`default` boards. Confirms, then moves
  the board dir to `boards/_archived/`.

All dashboard API endpoints accept `?board=<slug>` for board scoping. The
events WebSocket is pinned to a board at connection time; switching in
the UI opens a fresh WS against the new board.

### Switching boards in the Desktop app

In the Desktop app the board switcher sits in the header row at the top of
the Kanban page, beside the page title: a **Board** control showing the current board's
name and task count, with a chevron — hover it for "Switch board". Click
it to pick another board, or to rename, configure, export, import,
create, or archive boards. When Kanban is open in a split tile, the same
**Board** control sits in the board's own header row, after the task count.
Like the dashboard, the desktop keeps its own
selection (persisted locally) and does not move the CLI's `current`
pointer.


## File attachments

Tasks can carry file attachments — PDFs, images, source documents — so a
worker has the source material it needs without you pasting paths into the
body and hoping it finds them.

- **Upload** — open a task in the dashboard drawer and use the
  **Attachments** section's *Upload file* button (multiple files at once
  are fine). Each upload is capped at 25 MB.
- **Storage** — files land under
  `<hermes-home>/kanban/attachments/<task_id>/` for the default board, or
  `<hermes-home>/kanban/boards/<slug>/attachments/<task_id>/` for a named
  board. Set `HERMES_KANBAN_ATTACHMENTS_ROOT` to pin a custom location.
- **What the worker sees** — when the dispatcher hands a task to a worker,
  the worker's context includes an **Attachments** section listing each
  file's name and its **absolute path**. The worker has full file/terminal
  tool access, so it reads attachments directly (`read_file`, or shell
  tools like `pdftotext`).
- **Download / remove** — the drawer lists each attachment with a download
  link and a remove (×) control. Removing an attachment deletes its
  metadata row; the on-disk file is deleted only when no other attachment
  row still references it (a file shared by several tasks stays until its
  last reference is removed). From the CLI, `hermes kanban attach-rm
  ATTACHMENT_ID` removes an attachment the same way.

:::note Remote terminal backends
Attachment paths resolve directly on the **local** terminal backend, which
is the default for Kanban workers. If you run workers on a remote backend
(Docker, Modal), mount the board's `attachments/` directory into the
sandbox so the absolute paths in the worker context are reachable.
:::


## Quick start

The commands below are **you** (the human) setting up the board and creating tasks. Once a task is assigned, the dispatcher spawns the assigned profile as a worker, and from there **the model drives the task through `kanban_*` tool calls, not CLI commands** — see [How workers interact with the board](#how-workers-interact-with-the-board).

```bash
# 1. Create the board (you)
hermes kanban init

# 2. Start the gateway (hosts the embedded dispatcher)
hermes gateway start

# 3. Create a task (you — or an orchestrator agent via kanban_create)
hermes kanban create "research AI funding landscape" --assignee researcher

# 4. Watch activity live (you)
hermes kanban watch

# 5. See the board (you)
hermes kanban list
hermes kanban stats
```

When the dispatcher picks up `t_abcd` and spawns the `researcher` profile, the very first thing that worker's model does is call `kanban_show()` to read its task. It doesn't run `hermes kanban show t_abcd`.

### Gateway-embedded dispatcher (default)

The dispatcher runs inside the gateway process. Nothing to install, no
separate service to manage — if the gateway is up, ready tasks get picked
up on the next tick (60s by default).

```yaml
# config.yaml
kanban:
  dispatch_in_gateway: true        # default
  dispatch_interval_seconds: 60    # default
  review_dispatch: true            # default: spawn the assigned profile with
                                   # the bundled sdlc-review skill. Set false
                                   # for human-only review boards.
  # dispatch_profiles: [sage]       # unset (key omitted): this home may claim
                                   # cards for any existing profile. Set to a
                                   # list (or comma-separated string) of profile
                                   # names to restrict which assignees this home
                                   # claims. Fail-closed: an empty list, `null`
                                   # or a bare `dispatch_profiles:` claims
                                   # nothing, and so does an unreadable config.
```

Override the config flag at runtime via `HERMES_KANBAN_DISPATCH_IN_GATEWAY=0`
for debugging. Standard gateway supervision applies: run `hermes gateway
start` directly, or wire the gateway up as a systemd user unit (see the
gateway docs). Without a running gateway, `ready` tasks stay where they are
until one comes up — `hermes kanban create` warns about this at creation
time.

#### Workers and systemd cgroups

Workers are fire-and-forget processes that outlive the dispatcher tick, so
wherever the dispatcher runs inside a systemd unit the worker is launched in
its own transient scope (`systemd-run --user --scope --unit hermes-worker-kanban-<task>-run-<run>`)
and survives that unit's exit or restart. Creating the scope needs the
dispatching user's session bus (`/run/user/<uid>/bus`); on a system-level
install give the user one with `sudo loginctl enable-linger <user>`.

- **Gateway dispatcher** (`dispatch_in_gateway: true`, gateway under systemd):
  the scope is mandatory. If the bus is unreachable the spawn is refused and
  recorded on the card as an *infrastructure* failure — `spawn_failed` with
  `metadata.infrastructure: true`, the linger remedy in `last_failure_error`,
  a warning in the gateway log — and the card stays `ready`. It does **not**
  advance `consecutive_failures`, so a host blip never parks cards as a bare
  `blocked`; the respawn guard spaces the retries (`infrastructure_cooldown`,
  same window as the rate-limit cooldown) until the bus is back.
- **`hermes kanban dispatch` from your own unit** (a `Type=oneshot` timer, a
  sequencer service): the worker gets the same scope when the bus is
  reachable. Without one the worker is still spawned — inside *your* unit's
  cgroup — and the dispatcher logs once, loudly, that the unit's exit will kill
  it. `Type=oneshot` with the default `KillMode=control-group` loses every
  worker within a second of the pass finishing; either enable linger so the
  scope can be created, or set `KillMode=process` on that unit so its exit
  only kills the dispatcher itself.

Running `hermes kanban daemon` as a separate process is **deprecated**;
use the gateway. If you truly cannot run the gateway (headless host
policy forbids long-lived services, etc.) a `--force` escape hatch keeps
the old standalone daemon alive for one release cycle, but running both
a gateway-embedded dispatcher AND a standalone daemon against the same
`kanban.db` causes claim races and is not supported.

### Shared boards across homes

Mounting one `kanban.db` in several Hermes homes (containers, fleet hosts) shares
the board, but profile names are home-local and every home has a root profile
named `default` — so `default` collides by construction. The dispatcher's spawn
gate checks `profile_exists(assignee)` against the *claiming* home, and without
further configuration every home's dispatcher considers a card assigned to
`default` claimable, so the wrong home can claim and run it. Either give each
home unique profile names and never assign cards to `default` on a shared board,
or set `kanban.dispatch_profiles` per home to declare exactly which assignees
that home may claim — anything else lands in the dispatcher's
`skipped_nonspawnable` bucket instead of spawning, and no longer counts as
spawnable work for the gateway's wake-up probe.

### Idempotent create (for automation / webhooks)

```bash
# First call creates the task. Any subsequent call with the same key
# returns the existing task id instead of duplicating.
hermes kanban create "nightly ops review" \
    --assignee ops \
    --idempotency-key "nightly-ops-$(date -u +%Y-%m-%d)" \
    --json
```

### Bulk CLI verbs

All the lifecycle verbs accept multiple ids so you can clean up a batch
in one command:

```bash
hermes kanban complete t_abc t_def t_hij --result "batch wrap"
hermes kanban archive  t_abc t_def t_hij
hermes kanban unblock  t_abc t_def
hermes kanban block    t_abc "need input" --ids t_def t_hij
```

:::note Where an unblocked task lands
`unblock` restores the safe source phase: **`review`** for reviewer-origin work
whose parents are complete, **`ready`** for implementation work whose parents
are complete, or **`todo`** while any parent remains open. A `todo` task keeps
its source-phase provenance and returns to `review` or `ready` automatically
when the dependency gate clears. `unblock` never routes directly to `triage`.

If you unblock a task and it later shows up in **`triage`**, the unblock is not
what put it there. A subsequent *re-block for the same reason* did: after a task
is blocked → unblocked → re-blocked for the same cause `BLOCK_RECURRENCE_LIMIT`
times (default `2`), the unblock-loop breaker stops sending it back to `blocked`
— where a cron would just keep unblocking it — and routes it to `triage` for
orchestration attention. This is a deterministic DB guard, not an LLM judgment call, and
a task's body text cannot opt out of it: the recurrence counter deliberately
survives each unblock (it resets only on a successful `complete`). To keep an
unblocked task in the work pool, resolve *why it keeps re-blocking* (unfinished
parent, missing input, unmet capability) before unblocking, or raise
`BLOCK_RECURRENCE_LIMIT` if the loop is expected.
:::

## Enabling tools for a chat profile

The Desktop Kanban plugin displays the board; it does not grant the chat agent
permission to manage tasks. Enable the `kanban` toolset for the profile and
platform that should orchestrate work:

```bash
hermes -p planner tools enable kanban                      # CLI / TUI / Desktop chats
hermes -p planner tools enable kanban --platform telegram  # a gateway platform
```

Each platform has its own selection under `platform_toolsets.<platform>` in
`config.yaml`; the toolset is also a checkbox in `hermes tools` and the dashboard.
A gateway agent that has it can `kanban_create` from a chat and is auto-subscribed
to that task's completion/block notifications in the same thread. Start a new chat
after changing this setting; existing conversations retain their tool schemas and
prompt cache. `agent.disabled_toolsets` remains authoritative. Legacy top-level
`toolsets: [kanban]` is honoured as a fallback only when no platform selection was
saved; `all` alone is not a Kanban opt-in.

Dispatcher-owned workers receive their task lifecycle tools automatically.
`delegate_task` children do not gain permission to mutate the board.

## How workers interact with the board

**Workers do not shell out to `hermes kanban`.** When the dispatcher spawns a worker it sets `HERMES_KANBAN_TASK=t_abcd` in the child's env, and that env var flips on a dedicated **kanban toolset** in the model's schema. The same toolset is also available to orchestrator profiles that enable `kanban` in their toolsets config. These tools read and mutate the board directly via the Python `kanban_db` layer, same as the CLI does. A running worker calls these like any other tool; it never sees or needs the `hermes kanban` CLI.

| Tool | Purpose | Required params |
|---|---|---|
| `kanban_show` | Read the current task (title, body, prior attempts, parent handoffs, comments, full pre-formatted `worker_context`). Defaults to the env's task id. | — |
| `kanban_list` | List task summaries with filters for `assignee`, `status`, `tenant`, archived visibility, and limit. Intended for orchestrators discovering board work. | — |
| `kanban_complete` | Finish with `summary` + `metadata` structured handoff. | at least one of `summary` / `result` |
| `kanban_request_review` | Start same-card review with a durable `summary`, optional `metadata`, and optional reviewer profile. The task moves to `review`; this is not a block. | `summary` |
| `kanban_request_changes` | Reviewer verdict from an active review run. Closes that run, reapplies parent gating, and routes the task to its original implementer without block-loop accounting. | `reason` |
| `kanban_block` | Stop work and route by why: `kind=dependency` (waits in `todo`, auto-resumes when an incomplete parent finishes; with no open parent it is recorded as `needs_input` instead, since the wait could never be satisfied), `needs_input`/`capability`/`transient` (surface to a human). Repeated same-kind re-blocks auto-escalate to `triage`. | `reason` |
| `kanban_heartbeat` | Signal liveness during long operations. Pure side-effect. | — |
| `kanban_comment` | Append a durable note to the task thread. | `task_id`, `body` |
| `kanban_attach` | Attach a file to a task by passing its bytes inline (base64); stored under the task's attachments dir (25 MB cap). | file bytes + name |
| `kanban_attach_url` | Attach a file to a task by URL. | `url` |
| `kanban_attachments` | List a task's attachments. | — |
| `kanban_create` | (Orchestrators) fan out into child tasks with an `assignee`, optional `parents`, `skills`, etc. Returns `gated: true` + `gated_by` when an open parent parked the new card in `todo`. | `title`, `assignee` |
| `kanban_link` | (Orchestrators) add a `parent_id → child_id` dependency edge after the fact. Returns `gated: true` when the child was `ready` and got demoted back to `todo` because the parent is not done — the child will only run after the parent completes. Refused with `child is already running` when the child is already claimed — an edge added after the claim cannot serialise the run (a worker may still link its *own* running card ahead of a `kind=dependency` block). | `parent_id`, `child_id` |
| `kanban_unblock` | (Orchestrators) restore a blocked task to its source phase (`review` or `ready`), or `todo` while a parent remains open. | `task_id` |

A typical worker turn looks like:

```
# Model's tool calls, in order:
kanban_show()                                     # no args — uses HERMES_KANBAN_TASK
# (model reads the returned worker_context, does the work via terminal/file tools)
kanban_heartbeat(note="halfway through — 4 of 8 files transformed")
# (more work)
kanban_complete(
    summary="migrated limiter.py to token-bucket; added 14 tests, all pass",
    metadata={"changed_files": ["limiter.py", "tests/test_limiter.py"], "tests_run": 14},
)
```

An **orchestrator** worker fans out instead:

```
kanban_show()
kanban_create(
    title="research ICP funding 2024-2026",
    assignee="researcher-a",
    body="focus on seed + series A, North America, AI-adjacent",
)
# → returns {"task_id": "t_r1", ...}
kanban_create(title="research ICP funding — EU angle", assignee="researcher-b", body="…")
# → returns {"task_id": "t_r2", ...}
kanban_create(
    title="synthesize findings into launch brief",
    assignee="writer",
    parents=["t_r1", "t_r2"],                     # promotes to ready when both complete
    body="one-pager, 300 words, neutral tone",
)
kanban_complete(summary="decomposed into 2 research tasks + 1 writer; linked dependencies")
```

The "(Orchestrators)" tools — `kanban_list`, `kanban_create`, `kanban_link`, `kanban_unblock`, and `kanban_comment` on foreign tasks — are available through the same toolset; the convention (encoded in the auto-injected kanban guidance) is that worker profiles don't fan out or route unrelated work, and orchestrator profiles don't execute implementation work. Dispatcher-spawned workers are still task-scoped for destructive lifecycle operations and cannot mutate unrelated tasks.

### Why tools instead of shelling to `hermes kanban`

Three reasons:

1. **Backend portability.** Workers whose terminal tool points at a remote backend (Docker / Modal / SSH / a plugin sandbox) would run `hermes kanban complete` *inside* the container, where `hermes` isn't installed and `~/.hermes/kanban.db` isn't mounted. The kanban tools run in the agent's own Python process and always reach `~/.hermes/kanban.db` regardless of terminal backend.
2. **No shell-quoting fragility.** Passing `--metadata '{"files": [...]}'` through shlex + argparse is a latent footgun. Structured tool args skip it entirely.
3. **Better errors.** Tool results are structured JSON the model can reason about, not stderr strings it has to parse.

**Zero schema footprint on normal sessions.** A regular `hermes chat` session has zero `kanban_*` tools in its schema unless the active profile explicitly enables the `kanban` toolset for orchestrator work. Dispatcher-spawned task workers get task-scoped tools because `HERMES_KANBAN_TASK` is set; orchestrator profiles get the broader routing surface through config. No tool bloat for users who never touch kanban.

The auto-injected kanban guidance teaches the model which tool to call when and in what order. It is injected only for the dispatcher-spawned worker that owns the task: an interactive session that merely has the `kanban` toolset enabled keeps the tools but is not told it "has been assigned ONE task", and a `delegate_task` child or a cron run fired from inside a worker — which inherit the worker's `HERMES_KANBAN_TASK` — neither receives the worker protocol nor records a terminal outcome against the worker's card when its own turn budget runs out.

### Recommended handoff evidence

`kanban_complete(summary=..., metadata={...})` is intentionally flexible:
the summary is the human-readable closeout, and `metadata` is the
machine-readable handoff that downstream agents, reviewers, or dashboards can
reuse without scraping prose.

For engineering and review tasks, prefer this optional metadata shape:

```json
{
  "changed_files": ["path/to/file.py"],
  "verification": ["pytest tests/hermes_cli/test_kanban_db.py -q"],
  "dependencies": ["parent task id or external issue, if any"],
  "blocked_reason": null,
  "retry_notes": "what failed before, if this was a retry",
  "residual_risk": ["what was not tested or still needs human review"]
}
```

These keys are a convention, not a schema requirement. The useful property is
that every worker leaves enough evidence for the next reader to answer four
questions quickly:

1. What changed?
2. How was it verified?
3. What can unblock or retry this if it fails?
4. What risk is still deliberately left open?

Keep secrets, raw logs, tokens, OAuth material, and unrelated transcripts out of
`metadata`. Store pointers and summaries instead. If a task has no files or
tests, say so explicitly in `summary` and use `metadata` for the evidence that
does exist, such as source URLs, issue ids, or manual review steps.

### The worker lifecycle

Every profile that works kanban tasks automatically gets the worker lifecycle — it's injected into the worker's system prompt at spawn (the `KANBAN_GUIDANCE` block), so there is **nothing to install or configure**. It teaches the worker the full lifecycle in **tool calls**, not CLI commands:

1. On spawn, call `kanban_show()` to read title + body + parent handoffs + prior attempts + full comment thread.
2. `cd $HERMES_KANBAN_WORKSPACE` (via the terminal tool) and do the work there.
3. Call `kanban_heartbeat(note="...")` every few minutes during long operations. **If your work may run longer than 1 hour, call `kanban_heartbeat` at least once an hour** — the dispatcher reclaims tasks that have been running past `kanban.dispatch_stale_timeout_seconds` (default 4 h) with no heartbeat in the last hour, on the assumption the worker crashed without cleanup. A reclaim is benign (the task goes back to `ready` for re-dispatch without a failure-counter tick) but you lose your current run's progress.
4. Complete with `kanban_complete(summary="...", metadata={...})`, hand a code change off for same-card review with `kanban_request_review(summary="...")`, or `kanban_block(reason="...")` if stuck.

Normal tool activity also extends the claim automatically (the worker mirrors its in-process liveness onto the board about once a minute). That bridge only works for a process the dispatcher spawned itself: a process that carries `HERMES_DELEGATED_CHILD_CONTEXT` next to `HERMES_KANBAN_TASK` (a `delegate_task` descendant, or a hand-launched copy of a worker's environment) is fenced from the board — its auto-heartbeat logs one `kanban auto-heartbeat for task … refused` warning and `kanban_complete` / `kanban_request_review` refuse. Fix the launch (let the dispatcher spawn the worker) rather than exporting the marker away.

That final terminal board call (`kanban_complete` / `kanban_request_review` /
`kanban_block`; reviewers end with `kanban_complete` or `kanban_request_changes`)
is part of the worker
protocol. If the worker process exits with status 0 while the task is still
`running`, the dispatcher treats that as a protocol violation and emits a
`protocol_violation` event. A dispatcher-spawned worker whose turn failed
therefore exits non-zero: `1` for an ordinary failure, `75`
(`EX_TEMPFAIL`) when the provider was rate-limited, overloaded, returning
5xx or timing out, or the account hit a billing/quota wall — the dispatcher records that run as `rate_limited` and
requeues the task without counting a failure, so a quota window is never
booked as a protocol violation — and `78` (`EX_CONFIG`) when the provider
rejected something a retry cannot fix: the profile's credential (401/403,
revoked or invalid key), the model (404 / model not found) or the TLS chain.
That **terminal provider error** trips the circuit breaker on the first
occurrence: the dispatcher records the run as `crashed` with
`exit_kind: terminal_provider`, emits `gave_up` with `terminal_provider: true`
and parks the card `blocked` (sticky — `recompute_ready` will not auto-resume
it) with the provider's own words in `last_failure_error`, instead of
re-spawning into the same wall until `kanban.failure_limit` / `max_retries`
is spent. Both lanes get the same booking: a reviewer worker that dies on a
revoked key parks the card exactly like an implementer. `hermes kanban show`
surfaces it as *Provider rejected this profile's credential or model — blocked
after one attempt*; fix the assignee profile's provider (`hermes -p <profile>
auth` / `setup`), then `hermes kanban unblock <id>`. The worker also writes its exit code as the
last line of its own log (`[kanban-worker-exit] rc=<code>`), so a per-tick
`hermes kanban dispatch` process — which never reaped the worker and cannot
read its exit status — books the same death the same way the gateway-embedded
dispatcher does; a worker killed before it reaches that line is a plain
`crashed` (`pid <n> not alive`).

**Agent-side prevention:** Before the worker exits, Hermes injects up to two
synthetic nudges when it detects the model is about to stop without a terminal
board tool call. This catches the common case where the model narrates the next
step ("Let me write the report") and stops with `finish_reason=stop`. The nudge
reminds the model to call `kanban_complete`, `kanban_request_review` or `kanban_block`
immediately. A worker that already handed its card off (`kanban_request_review`, or
`kanban_request_changes` from a reviewer) is never nudged — the handoff is its terminal
call, and the nudge never asks it to `kanban_complete` a card that is under review. This
guard is active only for the dispatcher-spawned worker itself (`HERMES_KANBAN_TASK` is
set and the run owns that task) — `delegate_task` children and cron jobs run inside
the worker inherit the variable but are never nudged, since they have no board tools —
and can be disabled with `HERMES_KANBAN_STOP_NUDGE=0`.

**Dispatcher-side recovery:** If the nudges are exhausted or the worker crashes
before reaching the nudge, the dispatcher gives the violation a **bounded retry**
(up to `_PROTOCOL_VIOLATION_FAILURE_LIMIT` consecutive violations, default 3)
before auto-blocking the task instead of respawning it into the same loop. The
budget counts only *consecutive* clean-exit protocol violations — interleaved
rate-limited requeues are neutral, and any other failure kind resets the
streak — and a per-task `max_retries` overrides the bound. A card blocked by
this budget stays blocked (it is not auto-promoted like a below-`failure_limit`
breaker block) until `hermes kanban unblock <id>`, which also grants a fresh
retry budget. This usually means
the model wrote a plain-text answer and exited without using the Kanban tool
surface.

The lifecycle plus the load-bearing reference details (workspace kinds, deliverable `artifacts`, claiming created cards) ship in that system-prompt block, so every worker has them regardless of which profile it runs under — no per-profile skill setup required.

**Worker session names.** A worker's session is titled after its card (`Fix the swap modal`, or `Kanban task <id>` when the board row can't be read) at spawn, so `hermes sessions` and session search show the card, not a model's guess. Workers never make the auxiliary `title_generation` model call that names interactive sessions; a manual `/title` in a worker session still wins.

### Pinning extra skills to a specific task

Sometimes a single task needs specialist context the assignee profile doesn't carry by default — a translation job that needs the `translation` skill, a review task that needs `github-code-review`, a security audit that needs `security-pr-audit`. Rather than editing the assignee's profile every time, attach the skills directly to the task.

**From an orchestrator agent** (the usual case — one agent routing work to another), use the `kanban_create` tool's `skills` array:

```
kanban_create(
    title="translate README to Japanese",
    assignee="linguist",
    skills=["translation"],
)

kanban_create(
    title="audit auth flow",
    assignee="reviewer",
    skills=["security-pr-audit", "github-code-review"],
)
```

**From a human (CLI / slash command)**, repeat `--skill` for each one:

```bash
hermes kanban create "translate README to Japanese" \
    --assignee linguist \
    --skill translation

hermes kanban create "audit auth flow" \
    --assignee reviewer \
    --skill security-pr-audit \
    --skill github-code-review
```

**From the dashboard**, type the skills comma-separated into the **skills** field of the create-task dialog.

The dispatcher emits one `--skills <name>` flag per skill listed, so the worker spawns with all of them loaded on top of the auto-injected kanban guidance. The skill names must match skills that are actually installed on the assignee's profile (run `hermes skills list` to see what's available); there's no runtime install.

### Per-task model override

Pin a task's worker to a specific model (and optionally provider), independent of the assignee profile's default:

```bash
# At creation
hermes kanban create "hard refactor" --assignee coder \
    --model claude-opus-4.6 --provider anthropic

# Or later — takes effect on the next dispatch
hermes kanban set-model t_abcd claude-opus-4.6 --provider anthropic
hermes kanban set-model t_abcd none    # clear the override
```

The dispatcher spawns the worker with the pinned model (`--provider <name>` is passed when set; `--provider` requires a model). The dashboard's per-task model dropdown drives the same `model_override` field. With no override, the worker uses its profile's configured model.

### Cost strategy: frontier orchestrator, inexpensive workers

Kanban's per-profile configs make the planner/worker cost split natural. Decomposing a project into well-scoped cards takes frontier-level judgment; executing a card that already carries a clear goal, context, and handoff evidence usually doesn't — and the workers are where the vast majority of tokens are spent, so the worker model is where the cost lives. Run your orchestrator/dispatcher profile on a frontier model and point worker profiles at inexpensive models. Each profile has its own `config.yaml` under `~/.hermes/profiles/<name>/`, and the dispatcher injects the profile-scoped `HERMES_HOME` when it spawns `hermes -p <assignee>`, so each worker reads its own profile's model settings:

```yaml
# ~/.hermes/config.yaml (orchestrator / dispatcher profile)
model:
  default: "your-frontier-model"

# ~/.hermes/profiles/coder/config.yaml (worker profile)
model:
  default: "your-inexpensive-model"

# ~/.hermes/profiles/researcher/config.yaml (another worker profile)
model:
  default: "your-inexpensive-model"
```

For the occasional quality-sensitive card, pin just that task back to a stronger model with the [per-task model override](#per-task-model-override) (`--model`/`--provider` at create time, `hermes kanban set-model` later, or the dashboard's model dropdown) — no profile edits needed.

### Lifecycle plugin hooks

Board transitions fire [plugin hooks](./hooks.md#plugin-hooks): `kanban_task_claimed`, `kanban_task_completed`, and `kanban_task_blocked`, each carrying `task_id` and `profile_name`. Hooks fire **after** the board DB change commits, so callbacks always see durable state. Note the process split: `kanban_task_claimed` fires in the **dispatcher** process, while `kanban_task_completed`/`kanban_task_blocked` fire in the **worker** process — register the hook in the dispatcher profile to observe every transition centrally.

```python
def register(ctx):
    def on_blocked(task_id=None, profile_name=None, **kw):
        ctx.dispatch_tool("terminal", {"command": f"notify-send 'kanban blocked: {task_id}'"})
    ctx.register_hook("kanban_task_blocked", on_blocked)
```

### Goal-mode cards (`--goal`)

By default each worker gets **one shot** at its card — do the work, call `kanban_complete`/`kanban_block`, exit. Pass `--goal` (CLI) or `goal_mode=True` (the `kanban_create` tool / dashboard) to instead run that worker in a **goal loop**, the same Ralph-style engine behind the `/goal` slash command: after every turn an auxiliary judge checks the worker's output against the card's title + body (treated as the acceptance criteria), and if the work isn't done — and the turn budget remains — the worker keeps going **in the same session** until the judge agrees, the worker terminates the task itself, or the budget runs out (which **blocks** the card for human review rather than exiting silently). If the judge rules the goal **unachievable** as written, the card is blocked immediately with the judge's reason — an impossible card is never marked done, and `kanban complete` / `kanban request-review` on such a card are rejected with a pointer to `kanban block` or re-scoping.

```bash
hermes kanban create "Translate the docs site to French" \
    --body "Acceptance: every page translated, no English left, links intact." \
    --assignee linguist \
    --goal \
    --goal-max-turns 15      # optional; default 20
```

Use it for open-ended, multi-step, or "keep going until X is true" cards. Skip it for cheap one-shot work — the per-turn judge overhead isn't worth it, and the dispatcher's existing retry/circuit-breaker already handles transient worker failures. The judge is only as good as your goal text, so write the body as **explicit acceptance criteria**.

The judge gate on `kanban complete` / `kanban request-review` (and the matching `kanban_complete` / `kanban_request_review` tools) only rejects on a **real verdict**. If the judge call itself fails — relay error, auth, timeout — the handoff is allowed and a `goal judge unreachable … allowing lifecycle handoff` warning lands in the log, so an unreachable judge never blocks a human approval. The headless CLI gate sends the same per-task relay-affinity key (`kanban:<task-id>`) as `specify`/`decompose`, so relays that require a session key accept the judge request.

A goal-mode worker's **Worker log** (dashboard drawer, `hermes kanban log <id>`) carries the same live tool feed as any other worker's, plus one `kanban goal loop: turn N/M verdict=…` line per judged turn, so you can follow what the loop is doing while the card is running.

:::note Goal-mode cards borrow the `/goal` engine — they don't connect to it
`--goal` runs the continuation loop *inside that one card's worker session*. It shares the engine with the [`/goal` slash command](./goals), not the state: setting a `/goal` in a chat session never creates, claims, or moves a kanban card, and a goal-mode card's loop is invisible to any chat session's `/goal status`. If you want this conversation to keep iterating, use [`/goal`](./goals); if you want work on the board, create a card.
:::

### How the orchestrator behaves

A **well-behaved orchestrator does not do the work itself.** It decomposes the user's goal into tasks, links them, assigns each to one of the profiles you've set up, and steps back. The orchestrator guidance — anti-temptation rules, a Step-0 profile-discovery prompt (the dispatcher silently fails on unknown assignee names, so the orchestrator must ground every card in profiles that actually exist on your machine), and a decomposition playbook keyed on `kanban_create` / `kanban_link` / `kanban_comment` — is injected into the worker's system prompt automatically; there is nothing to install.

A canonical orchestrator turn (two parallel researchers handing off to a writer):

```
# Goal from user: "draft a launch post on the ICP funding landscape"
kanban_create(title="research ICP funding, NA angle",  assignee="researcher-a", body="…")  # → t_r1
kanban_create(title="research ICP funding, EU angle",  assignee="researcher-b", body="…")  # → t_r2
kanban_create(
    title="synthesize ICP funding research into launch post draft",
    assignee="writer",
    parents=["t_r1", "t_r2"],        # promoted to 'ready' when both researchers complete
    body="one-pager, neutral tone, cite sources inline",
)                                     # → t_w1
# Optional: add cross-cutting deps discovered later without re-creating tasks
kanban_link(parent_id="t_r1", child_id="t_followup")
kanban_complete(
    summary="decomposed into 2 parallel research tasks → 1 synthesis task; writer starts when both researchers finish",
)
```

The orchestrator guidance ships in the worker's system prompt automatically — there is nothing to install or sync per profile.

**Decide before you fan out.** Design decisions belong to the orchestrator, not to the workers. If two parallel cards would each have to pick the same thing — a naming scheme, a schema, a file format, an API shape — the orchestrator decides it once and stamps the decision into **both** card bodies. Workers cannot see sibling cards, so every child card body must carry every decision it depends on. Example: for the parallel cards "build the exporter" and "build the importer", don't let each worker invent its own file format — pick one up front (say, newline-delimited JSON with a `version` field) and write it into both bodies, or the two halves will never round-trip.

For best results, pair it with a profile whose toolsets are restricted to board operations (`kanban`, `gateway`, `memory`) so the orchestrator literally cannot execute implementation tasks even if it tries.

## Dashboard (GUI)

The `/kanban` CLI and slash command are enough to run the board headlessly, but a visual board is often the right interface for humans-in-the-loop: triage, cross-profile supervision, reading comment threads, and dragging cards between columns. Hermes ships this as a **bundled dashboard plugin** at `plugins/kanban/` — not a core feature, not a separate service — following the model laid out in [Extending the Dashboard](./extending-the-dashboard).

Open it with:

```bash
hermes kanban init      # one-time: create kanban.db if not already present
hermes dashboard        # "Kanban" tab appears in the nav, after "Skills"
```

### What the plugin gives you

- A **Kanban** tab showing one column per status: `triage`, `todo`, `ready`, `running`, `blocked`, `done` (plus `archived` when the toggle is on).
  - Queue columns list cards in dispatch order (priority, then oldest first — top card spawns next). The `done` column is history and lists newest-completed first; `hermes kanban list --status done --sort completed-desc` gives the same order on the CLI.
  - `triage` is the parking column for rough ideas. By default (`kanban.auto_decompose: true`), the dispatcher auto-runs the **decomposer** on tasks that land here. The built-in decomposer uses the `auxiliary.kanban_decomposer` model path, reads your profile roster (with descriptions), and fans the task out into a small graph of child tasks routed to the best-fit specialists. The original task stays alive as the parent of every child so its assignee (`kanban.orchestrator_profile`, else the assignee the task already had, else the active default profile) wakes back up to judge completion when everything finishes. Flip the **Orchestration: Auto/Manual** pill at the top of the page (emerald = Auto, muted gray = Manual), or by editing `config.yaml` directly. Both modes coexist with `hermes kanban specify` - that's still available as a single-task spec rewrite when you don't want fan-out.
- Cards show the task id, title, priority badge, tenant tag, assigned profile, comment/link counts, a **progress pill** (`N/M` children done when the task has dependents), and "created N ago". A per-card checkbox enables multi-select.
- **Per-profile lanes inside Running** — toolbar checkbox toggles sub-grouping of the Running column by assignee.
- **Live updates via WebSocket** — the plugin tails the append-only `task_events` table on a short poll interval; the board reflects changes the instant any profile (CLI, gateway, or another dashboard tab) acts. Reloads are debounced so a burst of events triggers a single refetch.
- **Drag-drop** cards between columns to change status. The drop sends `PATCH /api/plugins/kanban/tasks/:id` which routes through the same `kanban_db` code the CLI uses — the three surfaces can never drift. Moves into destructive statuses (`done`, `archived`, `blocked`) prompt for confirmation. Touch devices use a pointer-based fallback so the board is usable from a tablet.
- **Create-task dialog** — click `+` on any column header to open a modal with labeled fields: title, assignee, priority, skills, workspace kind/path (seeded from the board's project directory; per-task override), goal mode, and (optionally) a parent task from a dropdown over every existing task. Press Enter to create the task, Shift+Enter to insert a newline in the title field, or Escape to cancel. Creating from the Triage column automatically parks the new task in triage.
- **Multi-select with bulk actions** — shift/ctrl-click a card or tick its checkbox to add it to the selection. A bulk action bar appears at the top with batch status transitions, archive, and reassign (by profile dropdown, or "(unassign)"). Destructive batches confirm first. Per-id partial failures are reported without aborting the rest.
- **Click a card** (without shift/ctrl) to open a side drawer (Escape or click-outside closes) with:
  - **Editable title** — click the heading to rename.
  - **Editable assignee / priority** — click the meta row to rewrite.
  - **Editable description** — markdown-rendered by default (headings, bold, italic, inline code, fenced code, `http(s)` / `mailto:` links, bullet lists), with an "edit" button that swaps in a textarea. Markdown rendering is a tiny, XSS-safe renderer — every substitution runs on HTML-escaped input, only `http(s)` / `mailto:` links pass through, and `target="_blank"` + `rel="noopener noreferrer"` are always set.
  - **Dependency editor** — chip list of parents and children, each with an `×` to unlink, plus dropdowns over every other task to add a new parent or child. Cycle attempts are rejected server-side with a clear message.
  - **Status action row** (→ triage / → ready / → running / block / unblock / complete / archive) with confirm prompts for destructive transitions. For cards in the **Triage** column the row also exposes two LLM-driven actions: **⚗ Decompose** fans the task out into a graph of child tasks routed to specialist profiles by description, and **✨ Specify** does a single-task spec rewrite. Decompose falls back to specify-style promotion when the LLM decides the task doesn't benefit from fan-out, so it's a strict superset. Both are reachable from the CLI (`hermes kanban decompose <id>` / `specify <id>` / `--all`), from any gateway platform (`/kanban decompose <id>`), and programmatically via `POST /api/plugins/kanban/tasks/:id/decompose` and `…/specify`. Configure the models under `auxiliary.kanban_decomposer` and `auxiliary.triage_specifier` in `config.yaml`.
  - Result section (also markdown-rendered), comment thread with Enter-to-submit, the last 20 events.
- **Toolbar filters** — free-text search, tenant dropdown (defaults to `dashboard.kanban.default_tenant` from `config.yaml`), assignee dropdown, "show archived" toggle, "lanes by profile" toggle, and a **Nudge dispatcher** button so you don't have to wait for the next 60 s tick.

Visually the target is the familiar Linear / Fusion layout: dark theme, column headers with counts, coloured status dots, pill chips for priority and tenant. The plugin reads only theme CSS vars (`--color-*`, `--radius`, `--font-mono`, ...), so it reskins automatically with whichever dashboard theme is active.

### Auto vs Manual orchestration

The kanban board has two ways to handle a task you drop into the Triage column:

**Auto (default)** — `kanban.auto_decompose: true`. The gateway-embedded dispatcher runs the **decomposer** on each tick, capped by `kanban.auto_decompose_per_tick` (default 3 tasks per tick) so a bulk-load of triage tasks doesn't burst-spend the auxiliary LLM. The decomposer uses the built-in decomposition prompt plus the `auxiliary.kanban_decomposer` model path, reads your installed profiles + their descriptions, and asks the LLM to produce a JSON task graph: which tasks to spawn, who they go to, and which depend on which. The original triage task becomes the parent of every leaf in the graph, so it stays alive until the whole graph completes - and then promotes back to `ready` so its assignee (`kanban.orchestrator_profile`, else the assignee the task already had, else the active default profile) can judge completion and add more tasks if the work isn't done. This is the "drop a one-liner, walk away" flow.

A completed built-in fan-out is recorded atomically with its child graph. Moving
that root back to Triage does not create another graph; ordinary prerequisite
links do not prevent a task's first decomposition. The completion marker survives
event retention until the task is deleted. This is not semantic deduplication of
independently created manual graphs, nor a repair for previously pruned history.

When a new task omits its tenant, creation inherits the first nonempty tenant
among its parents, in supplied order. An explicit tenant (including the worker's
active tenant passed by tools) wins. Boards remain the hard isolation boundary.

**Manual** — `kanban.auto_decompose: false`. Triage tasks stay in triage until you act. Click the **⚗ Decompose** button on a card, run `hermes kanban decompose <id>` (or `--all`), or use `/kanban decompose <id>` from a chat. This matches the pre-decomposer behavior of the board, useful when you want full control over what runs when.

**Important boundary:** Manual mode disables only the built-in Triage decomposer. It does not prevent a profile from calling `kanban_create`, and it does not disable creator-session wake-ups. With `kanban.auto_subscribe_on_create: true`, a task's terminal event resumes the originating agent with a synthetic status turn so it can inspect the handoff and decide whether genuinely new follow-up work is needed. Set `auto_subscribe_on_create: false` when task completion should remain passive. For provenance, built-in decomposer children use `created_by=auto-decomposer`; tasks created by a resumed profile carry that profile name instead.

Flip between the two modes from the **Orchestration: Auto/Manual** pill at the top of the kanban page (emerald = Auto, muted gray = Manual), or by editing `config.yaml` directly. Both modes coexist with `hermes kanban specify` — that's still available as a single-task spec rewrite when you don't want fan-out.

The decomposer's routing decisions depend on profile descriptions, which is a per-profile labeling primitive you set with `hermes profile create --description "..."`, `hermes profile describe <name> --text "..."`, `hermes profile describe <name> --auto` (LLM-generates from the profile's installed skills + model), or the dashboard's per-profile editor in the expanded **Orchestration settings** panel. Profiles without a description still appear in the roster — they're routable by name, just less precisely. The decomposer NEVER lands a child task with `assignee=None`: when the LLM picks an unknown profile, the child gets routed to `kanban.default_assignee`, else the root task's assignee (if it names an existing profile), else the active default profile.

`kanban.orchestrator_profile` does not load that profile's prompt, skills, or custom logic into the decomposition call. It controls who owns the root/orchestration task after fan-out. To change the decomposer's model/provider, configure `auxiliary.kanban_decomposer`. To use a profile's custom task-splitting logic instead of the built-in decomposer, switch to Manual mode and have that profile create or decompose tasks explicitly.

Config knobs (all under `kanban:` in `~/.hermes/config.yaml`):

Use `hermes kanban routing-status TASK_ID --tenant TENANT` on the root or a worker card
to see the selected profiles, dependency graph, current runs and shared concurrency ceiling.
Both chat and CLI accept this command. A roster match, a default assignment and a previously
assigned operator choice have separate labels. The board records its planning inputs when
the decomposition is committed. Independent work may still wait for a host or profile slot.
If the proposed split would exceed the worker-card budget, Hermes keeps the original task
and its full description as a single assignment. Automatic Gateway planning uses a local
model. The worker-card budget measures generated cards, independently of provider usage accounting.

| Key | Default | Purpose |
|---|---|---|
| `auto_decompose` | `true` | Dispatcher auto-runs the built-in decomposer for Triage tasks every tick. It does not gate profile-driven `kanban_create` calls or creator wake turns. |
| `auto_decompose_per_tick` | `3` | Cap on decompositions per dispatcher tick. Excess defers to the next tick. |
| `orchestrator_profile` | `""` | Profile assigned to the root/orchestration task after decomposition. Empty = the root task keeps its own assignee, else the active default profile. |
| `default_assignee` | `""` | Where a child task lands when the LLM picks an unknown profile. Empty = fall back to the root task's assignee, else the active default. |
| `decomposition_max_cards` | `null` | Limit the total number of worker cards a decomposition can create, including nested decompositions and cards created by its workers. A retry of an existing card uses its original allocation. |
| `decomposition_max_parallel` | `null` | Limit concurrent claimed workers in the graph, including reviews. The planner can choose a narrower width. Existing host, profile and provider limits still apply. |
| `auto_subscribe_on_create` | `true` | When `kanban_create` runs inside a persistent gateway/TUI session, terminal events resume that originating agent with a synthetic status turn. Set to `false` for passive completion or to require explicit `kanban_notify-subscribe` calls. Independent of `auto_decompose`. |
| `notify_in_gateway` | `true` | Poll and deliver Kanban subscriptions from this gateway. Set to `false` on profiles that own no notification subscriptions to stop the idle five-second notifier poll. Independent of `dispatch_in_gateway`; non-dispatch gateways may still own profile-specific delivery adapters. |
| `done_sub_retention_days` | `30` | Notify subscriptions survive `done` (reopen-safe) and are removed on `archived`. The notifier GC purges subscriptions whose task has been `done` or `blocked` with no new events for this many days, bounding sub-table growth on boards that never archive. `0` disables the sweep. |

And the two auxiliary LLM slots:

| Key | Purpose |
|---|---|
| `auxiliary.kanban_decomposer` | Model that produces the task graph (called by Decompose). Set `provider`/`model` to override the main chat model. |
| `auxiliary.profile_describer` | Model that auto-generates profile descriptions (called by `hermes profile describe --auto`). |

### Architecture

The GUI is strictly a **read-through-the-DB + write-through-kanban_db** layer with no domain logic of its own:

<!-- ascii-guard-ignore -->
```
┌────────────────────────┐      WebSocket (tails task_events)
│   React SPA (plugin)   │ ◀──────────────────────────────────┐
│   HTML5 drag-and-drop  │                                    │
└──────────┬─────────────┘                                    │
           │ REST over fetchJSON                              │
           ▼                                                  │
┌────────────────────────┐     writes call kanban_db.*        │
│  FastAPI router        │     directly — same code path      │
│  plugins/kanban/       │     the CLI /kanban verbs use      │
│  dashboard/plugin_api.py                                    │
└──────────┬─────────────┘                                    │
           │                                                  │
           ▼                                                  │
┌────────────────────────┐                                    │
│  ~/.hermes/kanban.db   │ ───── append task_events ──────────┘
│  (WAL, shared)         │
└────────────────────────┘
```
<!-- ascii-guard-ignore-end -->

### REST surface

All routes are mounted under `/api/plugins/kanban/` and protected by the dashboard's ephemeral session token:

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/board?tenant=<name>&include_archived=…` | Full board grouped by status column, plus tenants + assignees for filter dropdowns |
| `GET` | `/tasks/:id` | Task + comments + events + links |
| `POST` | `/tasks` | Create (wraps `kanban_db.create_task`, accepts `triage: bool` and `parents: [id, …]`) |
| `PATCH` | `/tasks/:id` | Status / assignee / priority / title / body / result |
| `POST` | `/tasks/bulk` | Apply the same patch (status / archive / assignee / priority) to every id in `ids`. Per-id failures reported without aborting siblings |
| `POST` | `/tasks/:id/comments` | Append a comment |
| `POST` | `/tasks/:id/specify` | Run the triage specifier — auxiliary LLM fleshes out the task body and promotes it from `triage` to `todo`. Returns `{ok, task_id, reason, new_title}`; `ok=false` with a human-readable reason on "not in triage" / no aux client / LLM error is a 200, not a 4xx |
| `POST` | `/tasks/:id/decompose` | Run the kanban decomposer — auxiliary LLM produces a task graph and the helper atomically creates the children + links the root + flips `triage → todo`. Returns `{ok, task_id, reason, fanout, child_ids, new_title}`. Same 200-on-LLM-error convention as `/specify`. |
| `GET` | `/profiles` | List installed profiles with their descriptions (consumed by the dashboard's profile-description editor and the orchestrator picker). |
| `PATCH` | `/profiles/:name` | Set or clear a profile's description (user-authored — `description_auto: false`). Returns `{ok, profile, description}`. |
| `POST` | `/profiles/:name/describe-auto` | Generate a description for a profile via `auxiliary.profile_describer`. Persists with `description_auto: true` so the dashboard can surface a "review" badge. |
| `GET` | `/orchestration` | Read the kanban orchestration settings (`orchestrator_profile`, `default_assignee`, `auto_decompose`) plus the *resolved* effective values after fallbacks. |
| `PUT` | `/orchestration` | Update one or more of the three orchestration keys in `config.yaml`. Validates that non-empty profile names actually exist. |
| `POST` | `/links` | Add a dependency (`parent_id` → `child_id`) |
| `DELETE` | `/links?parent_id=…&child_id=…` | Remove a dependency |
| `POST` | `/dispatch?max=…&dry_run=…` | Nudge the dispatcher — skip the 60 s wait |
| `GET` | `/config` | Read `dashboard.kanban` preferences from `config.yaml` — `default_tenant`, `lane_by_profile`, `include_archived_by_default`, `render_markdown` |
| `WS` | `/events?since=<event_id>` | Live stream of `task_events` rows. Without `since` the stream starts at the board's current tail (the `/board` snapshot already holds the past); pass `since=<latest_event_id>` to catch up from there, or `since=0` to replay history |

Every handler is a thin wrapper — the plugin is ~700 lines of Python (router + WebSocket tail + bulk batcher + config reader) and adds no new business logic. A tiny `_conn()` helper opens `kanban.db` through `connect()`, which initializes it on the first read or write in each process and skips the schema pass and integrity probe after that, so a fresh install works whether the user opened the dashboard first, hit the REST API directly, or ran `hermes kanban init`.

### Dashboard config

Any of these keys under `dashboard.kanban` in `~/.hermes/config.yaml` changes the tab's defaults — the plugin reads them at load time via `GET /config`:

```yaml
dashboard:
  kanban:
    default_tenant: acme              # preselects the tenant filter
    lane_by_profile: true             # default for the "lanes by profile" toggle
    include_archived_by_default: false
    render_markdown: true             # set false for plain <pre> rendering
```

Each key is optional and falls back to the shown default.

### Security model

The dashboard's HTTP auth middleware [explicitly skips `/api/plugins/`](./extending-the-dashboard#backend-api-routes) — plugin routes are unauthenticated by design because the dashboard binds to localhost by default. That means the kanban REST surface is reachable from any process on the host.

The WebSocket takes one additional step: it requires the dashboard's ephemeral session token as a `?token=…` query parameter (browsers can't set `Authorization` on an upgrade request), matching the pattern used by the in-browser PTY bridge.

If you run `hermes dashboard --host 0.0.0.0`, every plugin route — kanban included — becomes reachable from the network. **Don't do that on a shared host.** The board contains task bodies, comments, and workspace paths; an attacker reaching these routes gets read access to your entire collaboration surface and can also create / reassign / archive tasks.

Tasks in `~/.hermes/kanban.db` are profile-agnostic on purpose (that's the coordination primitive). If you open the dashboard with `hermes -p <profile> dashboard`, the board still shows tasks created by any other profile on the host. Same user owns all profiles, but this is worth knowing if multiple personas coexist.

### Live updates

`task_events` is an append-only SQLite table with a monotonic `id`. The WebSocket endpoint holds each client's last-seen event id and pushes new rows as they land. When a burst of events arrives, the frontend reloads the (very cheap) board endpoint — simpler and more correct than trying to patch local state from every event kind. WAL mode means the read loop never blocks the dispatcher's `BEGIN IMMEDIATE` claim transactions.

### Extending it

The plugin uses the standard Hermes dashboard plugin contract — see [Extending the Dashboard](./extending-the-dashboard) for the full manifest reference, shell slots, page-scoped slots, and the Plugin SDK. Extra columns, tenant-filtered layouts, or full `tab.override` replacements are all expressible without forking this plugin. The dashboard has no per-card slot; on the desktop board, plugins add per-card labels through the `KANBAN_CARD_AREAS.badges` contribution area (see [Desktop Plugin SDK](../../developer-guide/desktop-plugin-sdk.md#kanban-card-badges)).

To disable without removing: add `dashboard.plugins.kanban.enabled: false` to `config.yaml` (or delete `plugins/kanban/dashboard/manifest.json`).

### Scope boundary

The GUI is deliberately thin. Everything the plugin does is reachable from the CLI; the plugin just makes it comfortable for humans. Auto-assignment, budgets, governance gates, and org-chart views remain user-space — a router profile, another plugin, or a reuse of `approval/gate.py` — exactly as listed in the out-of-scope section of the design spec.

## CLI command reference

This is the surface **you** (or scripts, cron, the dashboard) use to drive the board. Workers running inside the dispatcher use the `kanban_*` [tool surface](#how-workers-interact-with-the-board) for the same operations — the CLI here and the tools there both route through `kanban_db`, so the two surfaces agree by construction.

```
hermes kanban init                                     # create kanban.db + print daemon hint
hermes kanban create "<title>" [--body ...] [--assignee <profile>]
                                [--parent <id>]... [--tenant <name>]
                                [--workspace scratch|worktree|worktree:<path>|dir:<path>]
                                [--branch <name>]
                                [--priority N] [--triage] [--idempotency-key KEY]
                                [--max-runtime 30m|2h|1d|<seconds>]
                                [--max-retries N]
                                [--goal] [--goal-max-turns N]
                                [--skill <name>]...
                                [--json]
hermes kanban list [--mine] [--assignee P] [--status S] [--tenant T] [--archived]
        [--workflow-template-id <id>] [--current-step-key <key>]
        [--sort completed-desc|created|created-desc|priority|priority-desc|status|assignee|title|updated]
        [--json]
hermes kanban show <id> [--json]
hermes kanban assign <id> <profile>                    # or 'none' to unassign
hermes kanban reassign <id>... <profile>               # bulk re-assign tasks to a profile
hermes kanban edit <id> [--title ...] [--body ...]     # edit task title / body / priority in place
        [--priority N]
hermes kanban promote <id>...                          # move todo/blocked tasks to ready (recovery)
hermes kanban schedule <id> --at <ISO8601>             # set/clear a task's scheduled_at start time
hermes kanban diagnostics [--json]                     # board health snapshot (alias: diag)
hermes kanban link <parent_id> <child_id>
hermes kanban unlink <parent_id> <child_id>
hermes kanban claim <id> [--ttl SECONDS]
hermes kanban comment <id> "<text>" [--author NAME]

# Bulk verbs — accept multiple ids:
hermes kanban complete <id>... [--result "..."] [--force]
hermes kanban block <id> "<reason>" [--ids <id>...]
hermes kanban unblock <id>...
hermes kanban archive <id>...

hermes kanban request-review <id> [--summary "..."] [--metadata JSON] [--reviewer PROFILE]
hermes kanban request-changes <id> "<required changes>"               # active reviewer -> implementer
hermes kanban reopen-review  <id>... [--reason "..."]                 # changes requested: 'review' -> ready/todo

hermes kanban tail <id>                                # follow a single task's event stream
hermes kanban watch [--assignee P] [--tenant T]        # live stream ALL events to the terminal
        [--kinds completed,blocked,…] [--interval SECS]
hermes kanban heartbeat <id> [--note "..."]            # worker liveness signal for long ops
hermes kanban runs <id> [--json]                       # attempt history (one row per run)
hermes kanban assignees [--json]                       # profiles on disk + per-assignee task counts
hermes kanban dispatch [--dry-run] [--max N]           # one-shot pass
        [--failure-limit N] [--json]
hermes kanban daemon --force                           # DEPRECATED — standalone dispatcher (use `hermes gateway start` instead)
        [--failure-limit N] [--pidfile PATH] [-v]
hermes kanban stats [--json]                           # per-status + per-assignee counts
hermes kanban log <id> [--tail BYTES]                  # worker log from ~/.hermes/kanban/logs/
hermes kanban notify-subscribe <id>                    # gateway bridge hook (used by /kanban in the gateway)
        --platform <name> --chat-id <id> [--thread-id <id>] [--user-id <id>]
        [--chat-type dm|group|channel|thread] [--delivery-mode notify|notify+wake|wake]
hermes kanban notify-list [<id>] [--json]
hermes kanban notify-unsubscribe <id>
        --platform <name> --chat-id <id> [--thread-id <id>]
hermes kanban context <id>                             # what a worker sees
hermes kanban specify [<id> | --all] [--tenant T]      # flesh out a triage-column idea
        [--author NAME] [--json]                       #   into a full spec and promote to todo
hermes kanban gc [--event-retention-days N]            # workspaces + old events + old logs
        [--log-retention-days N]                       #   (negative N is rejected; 0 disables that sweep)
```

All commands are also available as a slash command in the interactive CLI and in the messaging gateway (see [`/kanban` slash command](#kanban-slash-command) below).

`--max-retries` is a per-task circuit-breaker override for the dispatcher. `--max-retries 1` blocks the task on the first non-successful attempt, while `--max-retries 3` allows two retries and blocks on the third failure. Omit it to use `kanban.failure_limit` from `config.yaml`, then the built-in default.

### Concurrency, scheduling, and child promotion config

| Config key | Default | What it does |
|------------|---------|--------------|
| `kanban.max_in_progress` | unset (memory-derived) | Caps the number of simultaneously running tasks. When the board already has N running, the dispatcher skips spawning more — useful for slow workers (local LLMs, resource-constrained hosts) so they finish what they have before more pile up and time out. Unset derives a default from system memory (`MemTotal / 512 MiB`, clamped 2–8; no cap where memory is unreadable). Invalid or below-1 values log a warning and behave as unset. Live: an edit applies on the next dispatcher tick, no gateway restart. |
| `kanban.max_in_progress_per_profile` | unset (unlimited) | Per-profile variant of `max_in_progress` — caps how many tasks any single assignee profile may run concurrently. Useful when one profile is slow or rate-limited but others should keep flowing. Applies alongside the board-wide `max_in_progress`; both must allow a spawn for it to proceed. Live like `max_in_progress`. |
| `kanban.dispatch_profiles` | unset (any existing profile) | Per-home claim allowlist for boards shared across Hermes homes. When the key is present, this home's dispatcher only claims cards whose assignee is listed — fail-closed: an empty list, `null` or a bare `dispatch_profiles:` claims nothing, and a config read that fails logs a warning and claims nothing; other assignees land in `skipped_nonspawnable`. Only omitting the key means "any existing profile". `hermes kanban diagnostics` prints the resolved value for this home (`any`, the listed names, or `none (fail-closed: …)`). See [Shared boards across homes](#shared-boards-across-homes). |
| `kanban.auto_promote_children` | `true` | After `decompose_triage_task()` produces children with no parent-blocker dependencies, they're automatically promoted to `ready` so the dispatcher can pick them up. Set to `false` to require manual review — children stay in `todo` until you promote them. |
| `kanban.default_workdir` | unset | Board-level default working directory applied to new tasks when neither `--workspace` nor the task itself overrides it. Per-task `workspace:` still wins. |

```yaml
kanban:
  max_in_progress: 2
  auto_promote_children: false
  default_workdir: ~/work/active-project
```

The concurrency caps — `kanban.max_in_progress`, `kanban.max_in_progress_per_profile` and
`kanban.max_spawn` — are re-read on every dispatcher tick, so an edit takes effect within one
`kanban.dispatch_interval_seconds` **without restarting the gateway** (a restart interrupts every
in-flight worker). A changed cap logs one line naming the old and new value. Lowering a cap never
stops a running worker: the dispatcher stops spawning until the running count is back under it.
A read the dispatcher cannot trust keeps the current caps and logs one warning: a `config.yaml`
that is empty or unreadable (as when an editor is mid-save), a `kanban` section that is not a
mapping, or a cap that is not a whole number. So a `max_spawn: 0` pause holds through a save.
The interval, failure limit, stale timeout, orphan reconcile and default assignee settings are
read once at gateway start.

### Scheduled task starts (`scheduled_at`)

Set `scheduled_at` on a task to delay dispatch until a specific time. The dispatcher skips ready tasks whose `scheduled_at` is in the future and picks them up on the first tick after that timestamp.

```bash
hermes kanban create "nightly backup audit" \
  --assignee ops --scheduled-at "2026-06-01T03:00:00Z"
```

### Respawn guard

The dispatcher refuses to re-spawn a ready or review task when its latest ended run recorded a quota/auth/429 error (`blocker_auth`; crashes and rate-limit requeues don't count, a card with no ended run, or whose latest run is a failed spawn, timeout or give-up with a NULL error, is judged on its last failure text, and completion, unblocking a blocked or scheduled card, a manual reclaim or `hermes kanban assign` to another profile clears it). For a ready task it also holds a successful run within the guard window (`recent_success`) and a recent task comment that links to a GitHub PR (`active_pr`). Two cooldowns hold a card without ever counting against it: `rate_limit_cooldown` after a quota-wall requeue and `infrastructure_cooldown` after the host refused to place the worker (no restart-safe systemd scope — see [Workers and systemd cgroups](#workers-and-systemd-cgroups)); both share the `HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS` window (default 300 s). This prevents repeat worker storms on the same bug or task while a human catches up. See the `respawn_guarded` row in the [event reference](#event-reference).

To see why a ready card is not spawning, run `hermes kanban dispatch --dry-run` — the output lists `Guarded (<reason>): <task id>` per held card (and `respawn_guarded`, `rate_limited`, `skipped_locked`, `memory_pressure` with `--json`). The gateway's and the standalone daemon's "dispatcher stuck" warning also names what the last tick held back, e.g. `Last tick held back: active_pr=1`.

`recent_success` and `active_pr` hold the **ready** lane only — they are the inputs to a review handoff, not signals against one. To have a reviewer, closer or other recovery profile pick up a card whose PR is already open, either move it to the review lane with `hermes kanban request-review <id>` (accepted from `ready` as well as `running`; the review-lane spawn is not subject to either guard) or hand the ready card to that profile with `hermes kanban assign <id> <profile>`: a handoff recorded *after* the PR comment — an operator reassign, a reviewer's changes-requested verdict, or a review reopen — lifts `active_pr` for the profile now named on the card, because that PR is exactly what it must work on. Only a change to a *different* profile counts: re-assigning the same profile, unassigning, or the dispatcher's own `kanban.default_assignee` fill-in does not lift the guard, so the assignee that opened the PR is still not re-spawned against it after a crash, reclaim or no-op reassign, and a newer PR comment posted after the handoff guards again. A deliberate re-queue after a success (drag `done→ready`, `unblock`, re-promotion) also lifts `recent_success`, so a manual re-run is never silently held for the whole window.

### Drag-to-delete and bulk delete (dashboard)

The dashboard exposes a **trash drop zone** on the kanban page — drag any card into it to delete the task (cascades through `task_events`, child links, and subscriptions). A confirmation prompt protects against accidents. Bulk delete is also reachable via `DELETE /api/plugins/kanban/tasks` with a JSON body `{"ids": ["t_abc", "t_def", ...]}`.

### Worker visibility endpoints

The dashboard plugin API now exposes these read-only endpoints (plus a run-control verb) for external monitors:

| Endpoint | Returns |
|----------|---------|
| `GET /api/plugins/kanban/workers/active` | Currently spawned workers with PID, profile, task id, started-at, last heartbeat |
| `GET /api/plugins/kanban/runs/{id}` | Single-run detail — task id, status, started/ended, exit code, log path |
| `POST /api/plugins/kanban/runs/{run_id}/terminate` | Terminate a reclaimable run — stops the worker and frees the task for re-dispatch |
| `GET /api/plugins/kanban/inspect` | Combined dispatcher snapshot — backlog, in-progress count vs. `max_in_progress`, recent events |

All of these are gated by the same dashboard plugin auth as the rest of the kanban plugin API.

### Kanban Swarm topology helper

`hermes kanban swarm` creates a durable **Kanban Swarm v1** graph in one shot: a completed root/blackboard card, N parallel worker cards, a verifier card gated on all workers, and a synthesizer card gated on the verifier. Shared swarm context (the "blackboard") is stored as structured JSON comments on the root card so any worker can read it.

Use `--max-parallel N` to set this swarm's worker ceiling. The configured decomposition ceiling
and any ancestor graph limits also apply. The card budget includes the workers, verifier and
synthesizer. When the requested topology cannot fit, the entire creation rolls back. Reusing
the same idempotency key in the same tenant returns the recorded topology. Inspect assignments
and live slot counts with `hermes kanban routing-status C:/Users/김형우/Adele-Project/hermes-adele-d04_ID --tenant TENANT`.

```bash
hermes kanban swarm "Design a multi-region failover plan" \
  --workers researcher,architect,sre \
  --verifier reviewer --synthesizer writer
```

The resulting graph is committed atomically: dispatchers and dashboard readers see either no new swarm or the complete topology, never a partially linked root/worker/verifier graph. It then dispatches normally — workers run in parallel, the verifier wakes after they all finish, and the synthesizer wakes after the verifier marks the work clean.

## `/kanban` slash command {#kanban-slash-command}

Every `hermes kanban <action>` verb is also reachable as `/kanban <action>` — from inside an interactive `hermes chat` session **and** from any gateway platform (Telegram, Discord, Slack, WhatsApp, Signal, Matrix, Mattermost, email, SMS). Both surfaces call the exact same `hermes_cli.kanban.run_slash()` entry point that reuses the `hermes kanban` argparse tree, so the argument surface, flags, and output format are identical across CLI, `/kanban`, and `hermes kanban`. You don't have to leave the chat to drive the board.

```
/kanban list
/kanban show t_abcd
/kanban create "write launch post" --assignee writer --parent t_research
/kanban comment t_abcd "looks good, ship it"
/kanban unblock t_abcd
/kanban dispatch --max 3
/kanban specify t_abcd                  # flesh out a triage one-liner into a real spec
/kanban specify --all --tenant engineering  # sweep every triage task in one tenant
```

Quote multi-word arguments the same way you would on a shell — `run_slash` parses the rest of the line with `shlex.split`, so `"..."` and `'...'` both work.

### Mid-run usage: `/kanban` bypasses the running-agent guard

The gateway normally queues slash commands and user messages while an agent is still thinking — that's what stops you from accidentally starting a second turn while the first is in flight. **`/kanban` is explicitly exempted from this guard.** The board lives in `~/.hermes/kanban.db`, not in the running agent's state, so reads (`list`, `show`, `context`, `tail`, `watch`, `stats`, `runs`) and writes (`comment`, `unblock`, `block`, `assign`, `archive`, `create`, `link`, …) all go through immediately, even mid-turn.

This is the whole point of the separation:

- A worker blocks waiting on a peer → you send `/kanban unblock t_abcd` from your phone and the dispatcher picks the peer up on its next tick. The blocked worker isn't interrupted — it just stops being blocked.
- You spot a card that needs human context → `/kanban comment t_xyz "use the 2026 schema, not 2025"` lands on the task thread and the *next* run of that task will read it in `kanban_show()`.
- You want to know what your fleet is doing without stopping the orchestrator → `/kanban list --mine` or `/kanban stats` inspects the board without touching your main conversation.

### Auto-subscribe on `/kanban create` (gateway only)

When you create a task from the gateway with `/kanban create "…"`, the originating chat (platform + chat id + thread id) is automatically subscribed to that task's terminal events (`completed`, `blocked`, `gave_up`, `crashed`, `timed_out`). You'll get one message back per terminal event — including the first line of the worker's result summary on `completed` — without having to poll or remember the task id.

```
you> /kanban create "transcribe today's podcast" --assignee transcriber
bot> Created t_9fc1a3  (ready, assignee=transcriber)
     (subscribed — you'll be notified when t_9fc1a3 completes or blocks)

… ~8 minutes later …

bot> ✓ t_9fc1a3 completed by transcriber
     transcribed 42 minutes, saved to podcast/2026-05-04.md
```

Subscriptions survive a task reaching `done` — completion is reversible (a reviewer or controller can reopen a done task), so the origin session keeps getting notified through reopen cycles. They auto-remove on `archived` (the irreversible end state). On boards that never archive, a GC sweep purges subscriptions for tasks that have sat in `done` or `blocked` with no new activity for `kanban.done_sub_retention_days` days (default 30; set 0 to disable), so stale rows don't accumulate forever. If you script a create with `--json` (machine output) the auto-subscribe is skipped — the assumption is that scripted callers want to manage subscriptions explicitly via `/kanban notify-subscribe`.

Dispatcher workers creating tasks through `kanban_create` or `hermes kanban create`
copy the owning task's durable notification subscriptions even without `parents`
dependency links. Destinations, route anchors, and delivery modes are preserved;
a passive subscription is not upgraded to a wake by auto-subscribe. This copies
existing subscriptions independently of `auto_subscribe_on_create`, which controls
adding the current conversation as a new destination. No destination is invented
for a bare CLI session or a worker whose owning task has no subscriptions.

For `kanban_create`, session lineage resolves in this order: explicit `session_id`,
the owning worker task's durable session, request-scoped API origin, then the
current session. A candidate id is stamped only when it has a row in the active
profile's `state.db` `sessions` table; an id that resolves nowhere (a session whose
row was never written, or an id inherited from another process) leaves
`session_id` NULL rather than pointing at a session no database can resolve.
Built-in decomposition also inherits its root's durable session. Session lineage is not itself a notification destination: changing
`session_id` does not replace existing subscriptions; use `notify-subscribe` and
`notify-unsubscribe` to change where events are delivered.

A chat-originated auto-subscribe is created in `notify+wake` mode: on a terminal event the destination agent both receives the passive message **and** takes a real turn, so it can read the board context and reply in its own voice. See [Delivery modes](#delivery-modes) below.

To stop new tasks from automatically subscribing the current chat, set this in
the originating profile's `config.yaml`:

```yaml
kanban:
  auto_subscribe_on_create: false
```

This applies to both the `kanban_create` tool and gateway `/kanban create`.
Task creation still succeeds; the gateway omits the subscription confirmation.
Existing subscriptions and inherited worker subscriptions remain in place. An
idempotent create retry also preserves an existing subscription's delivery
mode instead of replacing it with the automatic default. For a passive
notification on a particular task, explicitly use
`/kanban notify-subscribe <task-id> --platform <platform> --chat-id <chat-id> --delivery-mode notify`;
include `--thread-id <thread-id>` when targeting a thread. Passive `notify`
delivery does not start an agent turn. An explicit `notify+wake` or `wake`
subscription continues to request one.

### Output truncation in messaging

Gateway platforms have practical message-length caps. If `/kanban list`, `/kanban show`, or `/kanban tail` produce more than ~3800 characters of output, the response is truncated with a `… (truncated; use \`hermes kanban …\` in your terminal for full output)` footer. The CLI surface has no such cap.

### Autocomplete

In the interactive CLI, typing `/kanban ` and hitting Tab cycles through the built-in subcommand list (`list`, `ls`, `show`, `create`, `assign`, `link`, `unlink`, `claim`, `comment`, `complete`, `block`, `unblock`, `archive`, `tail`, `dispatch`, `context`, `init`, `gc`). The remaining verbs listed in the CLI reference above (`watch`, `stats`, `runs`, `log`, `assignees`, `heartbeat`, `notify-subscribe`, `notify-list`, `notify-unsubscribe`, `daemon`) also work — they're just not in the autocomplete hint list yet.

## Collaboration patterns

The board supports these eight patterns without any new primitives:

| Pattern | Shape | Example |
|---|---|---|
| **P1 Fan-out** | N siblings, same role | "research 5 angles in parallel" |
| **P2 Pipeline** | role chain: scout → editor → writer | daily brief assembly |
| **P3 Voting / quorum** | N siblings + 1 aggregator | 3 researchers → 1 reviewer picks |
| **P4 Long-running journal** | same profile + shared dir + cron | Obsidian vault |
| **P5 Human-in-the-loop** | worker blocks → user comments → unblock | ambiguous decisions |
| **P6 `@mention`** | inline routing from prose | `@reviewer look at this` |
| **P7 Thread-scoped workspace** | `/kanban here` in a thread | per-project gateway threads |
| **P8 Fleet farming** | one profile, N subjects | 50 social accounts |
| **P9 Triage specifier** | rough idea → `triage` → `hermes kanban specify` expands body → `todo` | "turn this one-liner into a spec'd task" |

## Handing context to follow-up cards (the parent link)

A parent link is not just a scheduling gate — it is the context handoff channel from a **completed** card to a new one. When you create a card with `--parent <done-card-id>`, two things happen:

1. **It's immediately eligible.** `create_task` sets status by parent state: a child whose parents are all `done` is created directly in `ready` — no waiting, no manual promotion. (Children of still-open parents sit in `todo` until `recompute_ready` promotes them when the last parent finishes.)
2. **The parent's handoff rides along.** The worker context assembled for the child (`build_worker_context`, what `kanban_show()` returns) contains a `## Parent task results` section with each parent's completion `summary` and `metadata`, verbatim:

```
## Parent task results
### t_77c26979 (completed just now)
Added exponential backoff with jitter to the retry helper.
_metadata_: `{"changed_files": ["hermes_cli/retry.py", "tests/test_retry.py"], "decisions": ["capped backoff at 60s", "jitter = full"]}`
```

This is why the pattern for follow-up work on a finished card is **a new child card, not reopening the done card**. Completed cards are immutable history — their context flows forward through the parent link. Same-card rework (retry loops on a failing card) is a different mechanism: prior attempts on the *same* card surface as "prior attempts" in that card's own context.

A worktree or branch alone is not a substitute: repo state tells the follow-up worker *what* the code looks like, but not *why* — the decisions, tests run, and files touched live in the parent's structured handoff, not in git. Evidence that didn't exist when the parent completed (e.g. a CI log that failed later) belongs in the new card's **body**.

```bash
# Implementation card t_impl is done. CI fails two hours later.
hermes kanban create "Fix CI failure from t_impl: test_retry flakes on 3.11" \
    --assignee coder \
    --parent t_impl \
    --body "$(cat <<'EOF'
CI run #4812 failed after t_impl merged.
Log excerpt: FAILED tests/test_retry.py::test_backoff_jitter - TimeoutError
Acceptance: tests/test_retry.py green on 3.11 and 3.12 in CI.
Use a fresh worktree/branch; do not force-push the original branch.
EOF
)"
```

The remediation worker spawns with the original card's summary and metadata (changed files, decisions) already in context, plus the fresh evidence you put in the body.

### Reconciling colliding worker branches

In engineering pipelines (P1/P2 with worktrees), two workers' branches can
conflict when merged. Don't let either worker self-adjudicate — the colliding
agent lacks its peer's context and reliably overwrites the other side or
abandons its own. Instead, create a reconciliation card assigned to a **third,
neutral profile** with **both** conflicted cards linked as parents: the parent
links carry both sides' completion summaries into the reconciler's context, so
it receives both diffs *and* both intents. The bundled
[`agent-merge-conflict-arbiter` optional skill](https://github.com/NousResearch/hermes-agent/blob/main/optional-skills/autonomous-ai-agents/agent-merge-conflict-arbiter/SKILL.md)
gives that worker the full procedure: classify each conflicted hunk, resolve
impartially, verify, and hand back a summary naming every decision.

### Collision hotspots in parallel campaigns

In wide campaigns some files become collision magnets: many workers each add a
little to the same file, nobody owns keeping it small, and it turns into the
site of constant merge conflicts. The mitigation is a comment convention, not a
new primitive. A worker that notices its diff keeps colliding with siblings in
one file — or that a file it touches keeps appearing in other cards' recent
comments — should not silently pile on. Instead it leaves a comment on its own
card with a recognizable prefix:

```
hotspot: hermes_cli/kanban_db.py — third conflicting edit to the dispatch loop this wave
```

and repeats the flag in its completion `metadata`. Orchestrators (or humans
reviewing the board) who see **two or more `hotspot:` comments naming the same
path** should create a dedicated refactor/decomposition card for that file
**before** queuing more work that touches it — splitting the magnet file is
cheaper than reconciling every future collision it would cause. For conflicts
that have *already* happened, use the reconciliation-card pattern above with
the `agent-merge-conflict-arbiter` optional skill; hotspot flagging is the upstream fix that keeps
the reconciler from becoming a standing lane.

## Multi-tenant usage

When one specialist fleet serves multiple businesses, tag each task with a tenant:

```bash
hermes kanban create "monthly report" \
    --assignee researcher \
    --tenant business-a \
    --workspace dir:~/tenants/business-a/data/
```

Workers receive `$HERMES_TENANT` and namespace their memory writes by prefix. The board, the dispatcher, and the profile definitions are all shared; only the data is scoped.

## Desktop notifications

The Desktop app's Kanban plugin surfaces the same terminal events natively — no gateway platform required. While the Kanban board's live event socket is connected, each `completed`, `blocked`, `gave_up`, `crashed`, `timed_out`, or routed-to-triage (`block_loop_detected`) event raises an in-app toast with the worker's handoff (summary, block reason, or error) and an "Open Kanban" action. When you're away from the Hermes window, the same event also fires a native OS notification (gated by **Settings ▸ Notifications ▸ Plugin notifications**), so a task hitting a blocker while you're in another app still reaches you.

Coverage window: desktop notifications ride the live event stream, so they fire only while the app is running with the Kanban plugin enabled. Events that land while the app is closed are not replayed as notifications on next launch — use a gateway subscription (below) for delivery that must survive the app being closed.

## Gateway notifications

When you run `/kanban create …` from the gateway (Telegram, Discord, Slack, etc.), the originating chat is automatically subscribed to the new task. The gateway's background notifier polls `task_events` every few seconds and delivers one message per terminal event (`completed`, `blocked`, `gave_up`, `crashed`, `timed_out`) to that chat. Completed tasks also send the first line of the worker's `--result` so you see the outcome without having to `/kanban show`.

You can manage subscriptions explicitly from the CLI — useful when a script / cron job wants to notify a chat it didn't originate from:

```bash
hermes kanban notify-subscribe t_abcd \
    --platform telegram --chat-id 12345678 --thread-id 7 \
    --chat-type group --delivery-mode notify+wake
hermes kanban notify-list
hermes kanban notify-unsubscribe t_abcd \
    --platform telegram --chat-id 12345678 --thread-id 7
```

A subscription removes itself automatically once the task reaches `done` or `archived`; no cleanup needed.

When an agent runs `notify-subscribe` from inside a gateway chat (through its terminal tool) and the
target is that same chat (and topic), a missing `--user-id` is filled with the sender of the turn. In groups with
`group_sessions_per_user` (the default), that keeps the wake in the participant's own session instead
of a second, shared one. Subscriptions to any other chat or topic never take the caller's id, and
neither does one given an explicit `--user-id-alt`.

Without `--thread-id`, the subscription targets the caller's own topic when it subscribes its own chat
from inside a gateway session. Otherwise it takes the thread of this task's existing subscription to the
same chat; when several exist, it takes the lowest thread id and names the others on stderr. A Telegram
DM target with nothing to infer from warns that the ping goes to the DM root.
`notify-unsubscribe` without `--thread-id` removes the matching row the same way: the chat's root-lane
subscription when there is one, else the caller's own topic, else the chat's only threaded subscription.

**Discord threads under `profile_routes`:** when the gateway multiplexes profiles and routes a *channel*
to a profile, a subscription created from the CLI for a *thread* in that channel needs the thread's route
anchors, or the notifier cannot match it to any route and skips it (logged once at WARNING). Pass them
explicitly — `--parent-chat-id <channel id>` and, for Discord, `--guild-id <guild id>`:

```bash
hermes kanban notify-subscribe t_abcd \
    --platform discord --chat-id <thread id> --thread-id <thread id> --chat-type thread \
    --parent-chat-id <channel id> --guild-id <guild id> --delivery-mode notify+wake
```

Subscriptions created from inside the chat (`/kanban create`, `kanban_create`) record these anchors automatically.
A Telegram forum topic, or a Slack DM thread, lives inside its own chat (`chat_id` is the group or DM, not
the thread), so it needs no `--parent-chat-id`: the notifier matches it against the route that names that chat.
That needs a stated `--chat-type` (`dm`, `group` or `channel`; the gateway records it for you). A row without one
may store the thread's own id as `chat_id`, so it still needs `--parent-chat-id` to reach a channel route.

### Delivery modes

`--delivery-mode` controls **how** the notifier reacts to a terminal event. Every subscription is in one of three modes (`notify` is the default and the original behavior):

| Mode | Passive message | Wakes the agent | Use it when |
|------|-----------------|-----------------|-------------|
| `notify` | yes | no | You just want a heads-up message in the chat (default). |
| `notify+wake` | yes | yes | You also want the destination agent to take a real turn — read the board context and reply in its own voice. Chat-originated auto-subscribes use this. |
| `wake` | no | yes | You only want the agent to act on the event, with no separate ping. |

For `notify+wake`, delivery completes only once the wake is admitted to the adapter's turn queue as well as the passive ping being sent. Missing handlers, rejected routes, and full queues are retried on later notifier ticks without expiring the subscription. Sent pings are checkpointed separately in SQLite, so a rejected wake does not repeat an already checkpointed ping. `notify` remains passive and never starts a turn. Admission is not a guarantee of model execution or a successful reply; normal turn gates still apply. This is not exactly-once delivery: a process crash between a send and its checkpoint can repeat the ping, and the existing claim-before-delivery cursor is not a crash-recoverable queue.

A "wake" forges a synthetic inbound message to the destination gateway agent so it takes a normal turn (reads the comment + result, reasons, replies) instead of getting a one-line passive notification. It only fires when the notifier runs inside a live gateway process; otherwise a `notify+wake` subscription still delivers its passive message, while a `wake`-only subscription does nothing in that process.

**Which events wake.** The ones that return a task outcome or require orchestration attention: `completed`, `blocked`, `gave_up`, `crashed`, `timed_out`, `review_requested` (a worker finished the implementation and handed off via `kanban_request_review`) and `block_loop_detected` (the task was routed to `triage` after repeated blocks). `status`, `archived` and `unblocked` are delivered but never wake — they are bookkeeping transitions, not attention signals. When a `completed` or `review_requested` event carries a summary, that handoff rides the wake turn, so the woken agent sees what the worker actually did.

`--chat-type` (`dm` | `group` | `channel` | `thread`) records the originating chat's type so a woken turn resolves the operator's **real** session: `build_session_key` keys groups, channels, and threads differently from DMs, so an inaccurate `chat_type` would route the wake into a separate, context-less session. The `/kanban` auto-subscribe and slash-command paths capture this automatically — you only set it by hand when subscribing a chat from a script or cron. Omit it to leave an existing subscription unchanged (new subscriptions default to `dm`).

### Multi-profile setups: delivery is profile-owned

In a one-gateway-per-profile deployment (one dispatcher, separate gateway
processes for `writer`, `admin`, etc. — see the [multi-gateway
guide](./kanban-multi-gateway.md)),
dispatch and delivery have separate owners:

- **Dispatch stays single-owner.** Exactly one gateway keeps
  `kanban.dispatch_in_gateway: true` and runs the dispatcher; every other
  gateway sets it to `false`.
- **Notification delivery is profile-owned.** Every gateway — including
  non-dispatch ones — runs the notifier and polls only subscriptions stamped
  with a profile whose platform adapters it hosts. A task created from the
  `writer` profile's Telegram gets its `completed`/`blocked` message delivered
  by the `writer` gateway, even though the `default` gateway did the
  dispatching.
- **Multiplex profiles pinned by `gateway.profile_routes`** can use the primary
  adapter when the subscription's persisted platform, chat, thread, scope and
  parent-channel anchors resolve to that exact served profile through
  `gateway.profile_routes` and the profile holds no adapter of its own for the
  subscription's platform. A connected secondary adapter for that platform
  remains authoritative; adapters the profile runs on *other* platforms do not
  block delivery (the shared bot is the only credential serving the pinned
  chat, for inbound turns and notifications alike). Unmatched, reassigned,
  disabled or ambiguous routes remain undelivered and retryable. Old rows
  missing required routing anchors are not guessed into a profile. Wake turns keep
  the destination profile's runtime scope and the authorized transport.
- **Stateless (`api_server`) subscriptions** carry a raw session id, which no
  `profile_routes` entry can anchor (there is no chat/thread/guild discriminator
  on a session). A served profile is authorized exactly when the subscription's
  session lives in that profile's own `state.db` — the shared listener mirrors
  `/p/<profile>/`, so the session store is the ownership proof, never the
  platform. The wake then runs in that profile's runtime scope and resumes that
  exact session in-process, so no second listener and no secondary
  `API_SERVER_KEY` is involved. A session that is unknown, stamped for another
  profile, or owned by an unserved profile stays undelivered and retryable, and
  the default profile's own `api_server` subscriptions are unaffected.
- **Legacy subscriptions** created before profile stamping (no
  `notifier_profile` on the row) are delivered only by the gateway that holds
  the actual dispatcher singleton lock, so two gateways never race for them.

Duplicate delivery across gateways is prevented by the atomic per-event claim
in the board DB. No relays, credential sharing, or extra dispatchers are
needed — each profile gateway simply delivers through its own adapters.

## Runs — one row per attempt

Canonical workers execute through the assigned profile's gateway owner. The local
transport carries the dispatcher's exact board database path, including custom
paths and shared boards assigned to another profile; it does not create a separate
transcript writer. The owner validates the task/run/claim and freezes its policy.

If the owner or managed worker disappears with an **unknown** admission while the
interpreter the owner bound to the attempt (its `worker_bound` event) may still be
running, the card keeps its run and claim: expired claims, stale heartbeats and
runtime limits do not reexecute that ambiguous attempt, and an unavailable owner
ledger also pauses reclaim. Once that bound interpreter is itself dead, nothing can
still be running the attempt, so the crash sweep reclaims it like any dead worker:
the run closes as crashed and the card returns to `ready` (or `review`) under the
normal crash budget, which can re-execute effects the lost attempt already had.
A run that never bound an interpreter is released the same way once its owner has
settled the admission (a lost card attempt's admission settles `interrupted`):
when every worker pid recorded for the run is dead, or, with none recorded, once
its claim has expired, the run closes as crashed (reclaimed if its claim had already
lapsed) and the card returns to `ready`
under the same crash budget. Resolving an unknown admission explicitly
(`prompt.resolve_unknown` with its admission ID and execution generation) settles
it the same way, so it can lead to another attempt. To avoid that, inspect the
effects and complete or block the card first; unblock a blocked card only when a
new attempt is intended. Confirmed timeouts and provider rate-limit results retain their ordinary
retry/failure-accounting behavior.

A task is a logical unit of work; a **run** is one attempt to execute it. When the dispatcher claims a ready task it creates a row in `task_runs` and points `tasks.current_run_id` at it. When that attempt ends — completed, blocked, crashed, timed out, spawn-failed, reclaimed — the run row closes with an `outcome` and the task's pointer clears. A task that's been attempted three times has three `task_runs` rows.

Why two tables instead of just mutating the task: you need **full attempt history** for real-world postmortems ("the second reviewer attempt got to approve, the third merged"), and you need a clean place to hang per-attempt metadata — which files changed, which tests ran, which findings a reviewer noted. Those are run facts, not task facts.

Runs are also where **structured handoff** lives. When a worker completes a task (via `kanban_complete(...)`) it can pass:

- `summary` (tool param) / `--summary` (CLI) — human handoff; goes on the run; downstream children see it in their `build_worker_context`.
- `metadata` (tool param) / `--metadata` (CLI) — free-form JSON dict on the run; children see it serialized alongside the summary.
- `result` (tool param) / `--result` (CLI) — short log line that goes on the task row (legacy field, kept for back-compat).

Downstream children read the most recent completed run's summary + metadata for each parent. Retrying workers read the prior attempts on their own task (outcome, summary, error) so they don't repeat a path that already failed.

```
# What a worker actually does — a tool call, from inside the agent loop:
kanban_complete(
    summary="implemented token bucket, keys on user_id with IP fallback, all tests pass",
    metadata={"changed_files": ["limiter.py", "tests/test_limiter.py"], "tests_run": 14},
    result="rate limiter shipped",
)
```

The same handoff is reachable from the CLI when you (the human) need to close out a task a worker can't — e.g. a task that was abandoned, or one you marked done manually from the dashboard:

```bash
hermes kanban complete t_abcd \
    --result "rate limiter shipped" \
    --summary "implemented token bucket, keys on user_id with IP fallback, all tests pass" \
    --metadata '{"changed_files": ["limiter.py", "tests/test_limiter.py"], "tests_run": 14}'

# Review the attempt history on a retried task:
hermes kanban runs t_abcd
#   #  OUTCOME       PROFILE           ELAPSED  STARTED
#   1  blocked       worker               12s  2026-04-27 14:02
#        → BLOCKED: need decision on rate-limit key
#   2  completed     worker                8m   2026-04-27 15:18
#        → implemented token bucket, keys on user_id with IP fallback
```

Runs are exposed on the dashboard (Run History section in the drawer, one coloured row per attempt) and on the REST API (`GET /api/plugins/kanban/tasks/:id` returns a `runs[]` array). `PATCH /api/plugins/kanban/tasks/:id` with `{status: "done", summary, metadata}` forwards both to the kernel, so the dashboard's "mark done" button is CLI-equivalent. `task_events` rows carry the `run_id` they belong to so the UI can group them by attempt, and the `completed` event embeds the first-line summary in its payload (capped at 400 chars) so gateway notifiers can render structured handoffs without a second SQL round-trip.

**Bulk close caveat.** `hermes kanban complete a b c --summary X` is refused — structured handoff is per-run, so copy-pasting the same summary to N tasks is almost always wrong. Bulk close *without* `--summary` / `--metadata` still works for the common "I finished a pile of admin tasks" case.

**Dependency refusal on complete names the parents.** `kanban_complete` / `hermes kanban complete` / the dashboard's "mark done" and "request review" actions (single and bulk) on a card whose direct parent is not `done`/`archived` (a parent reopened mid-run, or an edge that predates the running-child refusal) reports `unsatisfied parent dependencies: t_… (todo)` instead of the generic "unknown id, stale run, or already terminal" text; the card stays in-flight. `kanban_show` lists the same parents under `unsatisfied_parents`, and `hermes kanban show` / `hermes kanban diagnostics` / the dashboard raise a `running_with_open_parents` warning on a running card in that state. Finish the parent or `hermes kanban unlink <parent> <child>`; there is no force path through the dependency gate.

**Live-claim guard on complete.** A `running` task whose worker holds a live claim is only completed by that worker (`kanban_complete` from inside the run) or by an explicit operator override: `hermes kanban complete <id> --force` and the dashboard's "mark done" action. A claim-less `hermes kanban complete <id>` or an orchestrator session's `kanban_complete` is refused with a pointer to `--force` / `hermes kanban reclaim`, so a second session can no longer close a live worker's run underneath it. Completing `ready`, `blocked` or `review` cards without a claim is unchanged.

**Reclaimed runs from status changes.** If you drag a running task off `running` in the dashboard (back to `ready`, or straight to `todo`), or archive a task that was still running, the in-flight run closes with `outcome='reclaimed'` rather than being orphaned. The `task_runs` row is always in a terminal state when `tasks.current_run_id` is `NULL`, and vice versa — that invariant holds across CLI, dashboard, dispatcher, and notifier.

**Synthetic runs for never-claimed completions.** Completing or blocking a task that was never claimed (e.g. a human closes a `ready` task from the dashboard with a summary, or a CLI user runs `hermes kanban complete <ready-task> --summary X`) would otherwise drop the handoff. Instead the kernel inserts a zero-duration run row (`started_at == ended_at`) carrying the summary / metadata / reason so attempt history stays complete. The `completed` / `blocked` event's `run_id` points at that row.

**Live drawer refresh.** When the dashboard's WebSocket event stream reports new events for the task the user is currently viewing, the drawer reloads itself (via a per-task event counter threaded into its `useEffect` dependency list). Closing and reopening is no longer required to see a run's new row or updated outcome.

### Forward compatibility

Two nullable columns on `tasks` are reserved for v2 workflow routing: `workflow_template_id` (which template this task belongs to) and `current_step_key` (which step in that template is active). The v1 kernel ignores them for routing but lets clients write them, so a v2 release can add the routing machinery without another schema migration.

## Event reference

Every transition appends a row to `task_events`. Each row carries an optional `run_id` so UIs can group events by attempt. Kinds group into three clusters so filtering is easy (`hermes kanban watch --kinds completed,gave_up,timed_out`):

**Lifecycle** (what changed about the task as a logical unit):

| Kind | Payload | When |
|---|---|---|
| `created` | `{assignee, status, parents, tenant}` | Task inserted. `run_id` is `NULL`. |
| `promoted` | — | `todo → ready` because all parents hit `done`. `run_id` is `NULL`. |
| `claimed` | `{lock, expires, run_id}` | Dispatcher atomically claimed a `ready` task for spawn. |
| `completed` | `{result_len, summary?}` | Worker wrote `--result` / `--summary` and task hit `done`. `summary` is the first-line handoff (400-char cap); full version lives on the run row. If `complete_task` is called on a never-claimed task with handoff fields, a zero-duration run is synthesized so `run_id` still points at something. |
| `blocked` | `{reason, kind, recurrences}` | Worker or human flipped the task to `blocked`. `kind` is the typed block reason (`needs_input`, `capability`, `transient`, or `null` for a generic block); `recurrences` is the unblock-loop counter. A `kind=dependency` block with no incomplete parent lands here as `needs_input` (payload adds `requested_kind: dependency`, `rekind_reason: no_open_parent`) because `todo` would only get it re-promoted and respawned on the next dispatch tick. Synthesizes a zero-duration run when called on a never-claimed task with `--reason`. |
| `dependency_wait` | `{reason, kind}` or `{reason: parent_not_done, demoted: true, parent}` | Worker blocked with `kind=dependency` while at least one parent is still open — the task is only waiting on another task, so it routes to `todo` (parent-gated, auto-promoted) instead of `blocked` and no recurrence is counted. No human needed. Also emitted when `link`/`kanban_link` puts a `ready` child under a parent that is not `done`: the child drops back to `todo` and this event records why (the `ready → running` claim re-checks parents, so nothing can run it until the parent completes or the link is removed with `hermes kanban unlink`). |
| `block_loop_detected` | `{reason, kind, recurrences, limit}` | A task was unblocked and re-blocked for the same reason `BLOCK_RECURRENCE_LIMIT` times (default 2). Instead of landing in `blocked` again — where a cron would keep unblocking it — it routes to `triage` for orchestration attention, breaking the unblock↔re-block loop. |
| `unblocked` | — | `blocked → ready` (or `todo` if parents are still open), either manually or via `/unblock`. Resets the dispatcher's `consecutive_failures` but deliberately preserves `block_recurrences` so the loop breaker keeps its memory. `run_id` is `NULL`. |
| `archived` | — | Hidden from the default board. If the task was still running, carries the `run_id` of the run that was reclaimed as a side effect. |

**Edits** (human-driven changes that aren't transitions):

| Kind | Payload | When |
|---|---|---|
| `assigned` | `{assignee}` | Assignee changed (including unassignment). |
| `edited` | `{fields}` | Title or body updated. |
| `reprioritized` | `{priority}` | Priority changed. |
| `status` | `{status}` | Dashboard drag-drop wrote a status directly (e.g. `todo → ready`). Carries the `run_id` of the run that was reclaimed when dragging off `running`; otherwise `run_id` is NULL. |

**Worker telemetry** (about the execution process, not the logical task):

| Kind | Payload | When |
|---|---|---|
| `spawned` | `{pid}` | Dispatcher successfully started a worker process. |
| `worker_registered` | `{pid, started_at}` | The dispatcher died after starting the worker but before recording its pid, so the worker recorded it itself before its first model call. Liveness checks then see it and an expired claim is extended instead of spawning a second worker. A worker whose run was reclaimed before it got that far exits without working the card. |
| `heartbeat` | `{note?}` | Worker called `hermes kanban heartbeat $TASK` to signal liveness during long operations. |
| `reclaimed` | `{stale_lock}` | Claim TTL expired without a completion; task goes back to `ready`. An automatic reclaim counts as one non-successful attempt toward the `gave_up` breaker (a claim that never spawned a worker would otherwise loop claim → reclaim → claim forever); an operator `reclaim` resets the counter instead. |
| `crashed` | `{pid, claimer, exit_kind?, exit_code?, worker_output?}` | Worker PID no longer alive but TTL hadn't expired yet. `worker_output` is the tail of the worker's own log (its final response or the rendered provider error, chrome stripped, ≤ 400 chars) and is also appended to the task's `last_failure_error`, so the board shows *why* instead of only the exit code. |
| `timed_out` | `{pid, elapsed_seconds, limit_seconds, sigkill}` | `max_runtime_seconds` exceeded; dispatcher SIGTERM'd (then SIGKILL'd after 5 s grace) and re-queued. |
| `stale` | `{elapsed_seconds, last_heartbeat_at, heartbeat_age_seconds, timeout_seconds, pid, terminated}` | Task ran longer than `kanban.dispatch_stale_timeout_seconds` (default 4 h) AND no `kanban_heartbeat` arrived in the last hour. Dispatcher SIGTERM'd the host-local worker (if any), reset the task to `ready` for re-dispatch. Does NOT tick the failure counter (stale is dispatcher-side absence detection, not a worker fault). Workers running long operations should call `kanban_heartbeat` at least once an hour to avoid this. |
| `reconciled` | `{reason, claim_lock, claim_expires, worker_pid}` | Orphaned-card reconciliation: the card was `running` with broken claim bookkeeping (`claim_lock` or `claim_expires` NULL — crash mid-claim, manual SQL, DB restore) and no live worker, so none of the TTL/crash/stale paths could ever recover it. The dispatcher requeued it to `ready` with an explanatory comment. Gated by `kanban.reconcile_orphans` in config.yaml (default `true`). |
| `respawn_guarded` | `{reason}` | Dispatcher refused to re-spawn this ready or review task this tick. Reasons: `infrastructure_cooldown` (the host refused the last spawn — no restart-safe systemd scope — and the cooldown has not elapsed; never counted against the card), `rate_limit_cooldown` (the last run hit a quota wall; same cooldown, never counted), `blocker_auth` (the latest ended run — or, with none, the card's last failure — recorded a quota/auth/429 error that has not been cleared; crashes and rate-limit requeues don't count. It does not expire: it lifts when a newer run ends without such an error (a failed spawn, timeout or give-up with a NULL error still falls back to the last failure) or the stamp is cleared by completion, unblocking a blocked or scheduled card, a manual reclaim or reassignment to another profile), `recent_success` (ready lane only: a completed run happened in the last hour — wait for review before re-running), `active_pr` (ready lane only: a GitHub PR URL appears in a recent comment — a prior worker already opened a PR). The task stays in its lane; the next tick gets another chance to spawn. A guarded tick is not a failure: `consecutive_failures` and the `gave_up` breaker only advance on real spawn or run failures. |
| `spawn_failed` | `{error, failures}` | One spawn attempt failed (missing PATH, workspace unmountable, …). Counter increments; task returns to `ready` for retry. |
| `skipped_nonspawnable` | `{assignee}` | Dispatcher refused to spawn because the assignee profile does not exist in this home (or is not in `kanban.dispatch_profiles`, or a plugin runs it elsewhere). Written once per card — repeated only when another event landed in between — so `show`/`tail` name the missing profile without a row per tick. The card stays in `ready`; reassign it or install the profile. |
| `protocol_violation` | `{pid, claimer, exit_code, protocol_violation, worker_output?}` | Worker exited successfully while the task was still `running`, usually because it answered without a terminal board call (`kanban_complete`, `kanban_request_review` or `kanban_block`). Emitted on every violation (the payload's `protocol_violation: true` marker is copied into the run metadata and feeds the violation-only retry budget). Below the budget — up to `_PROTOCOL_VIOLATION_FAILURE_LIMIT` (default 3) *consecutive* violations, per-task `max_retries` overriding — the task simply returns to `ready` for another attempt; when the streak reaches the bound the dispatcher also emits `gave_up` and auto-blocks. `worker_output` carries the worker's own last printed text (usually its explanation of why it stopped), also folded into `last_failure_error` and shown to the retry worker as the prior-attempt error. |
| `gave_up` | `{failures, effective_limit, limit_source, error, terminal_provider?}` | Circuit breaker fired after N consecutive non-successful attempts. Task auto-blocks with the last error. The effective limit resolves as task `max_retries`, then dispatcher `failure_limit` / `kanban.failure_limit`, then the built-in default. `terminal_provider: true` means the worker exited `78` on a provider error a retry cannot fix (credential revoked, model gone) — including a startup credential failure that explicitly requires re-login (`hermes auth` / `setup`), which exits `78` before the first turn; other startup failures exit `1` — and the breaker fired on that first attempt, sticky, regardless of the limit. |

`hermes kanban tail <id>` shows these for a single task. `hermes kanban watch` streams them board-wide.

## Out of scope

Kanban is deliberately single-host. `~/.hermes/kanban.db` is a local SQLite file and the dispatcher spawns workers on the same machine. Running a shared board across two hosts is not supported — there's no coordination primitive for "worker X on host A, worker Y on host B," and the crash-detection path assumes PIDs are host-local. If you need multi-host, run an independent board per host and use `delegate_task` / a message queue to bridge them.
