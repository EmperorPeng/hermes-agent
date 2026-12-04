---
title: Deliverable Mode (Artifacts in Chat)
sidebar_label: Deliverable Mode
description: How the agent ships generated charts, PDFs, spreadsheets, and other files as native attachments in messaging platforms.
---

# Deliverable Mode

When Hermes Agent runs inside a messaging gateway (Slack, Discord, Telegram,
WhatsApp, Signal, etc.), it can deliver generated files directly into the
chat — not as paths the user has to copy, but as native attachments.

A chart shows up as an inline image. A PDF report shows up as a file
download. A spreadsheet uploads as `.xlsx`. The agent does not need to
write a `MEDIA:` tag or do anything special — it just generates the file
and mentions its absolute path in the response. The gateway picks the path
out of the text, removes it from the visible message, and uploads the
file natively.

## How it works

Three pieces fit together:

1. **The agent has tools that produce files.** `execute_code` for charts via
   matplotlib, the `microsoft-office` skill for Word documents, spreadsheets
   and decks, the `pdf` and `latex-pdf-report` skills for PDFs, `image_generate` for images,
   `text_to_speech` for audio, and so on.

2. **The gateway scans agent responses for file paths.** Any absolute path
   (`~/.hermes/cache/scratch/...`) or home-relative path (`~/...`) ending in a supported
   extension gets extracted. Paths inside code blocks and inline code are
   ignored so code samples are never mutilated.

3. **The gateway dispatches by file type.** Images embed inline where the
   platform supports it; videos embed inline; audio routes to voice/audio
   attachments; everything else uploads as a file attachment.

## Supported file extensions

| Category | Extensions | Delivery |
|---|---|---|
| Images | `.png .jpg .jpeg .gif .webp .bmp .tiff .svg` | Inline embed |
| Video | `.mp4 .mov .avi .mkv .webm .3gp` | Inline embed (where supported) |
| Audio | `.mp3 .m2a .wav .ogg .opus .m4a .flac` | Voice / audio attachment |
| Documents | `.pdf .docx .doc .odt .rtf .txt .md .epub` | File upload |
| Data | `.xlsx .xls .ods .csv .tsv .json .xml .yaml .yml` | File upload |
| Geospatial | `.kmz .kml .geojson .gpx` | File upload |
| Presentations | `.pptx .ppt .odp .key` | File upload |
| Archives | `.zip .tar .gz .tgz .bz2 .xz .7z .rar .apk .ipa` | File upload |
| Web | `.html .htm` | File upload |

`.py`, `.log`, and other source-file extensions are intentionally excluded so
the agent doesn't auto-ship arbitrary source files; if you want to send code
to the user, use a code block.

## Encouraging the agent to produce artifacts

The agent doesn't reach for artifacts by default — it has to know to.
Two ways to nudge it:

**Per-session:** ask explicitly ("send me the comparison as a chart",
"return the data as a CSV") or write your own custom-instructions /
personality entry that biases toward artifact-style replies on
messaging platforms.

**Project-level:** add the bias to `AGENTS.md` / `CLAUDE.md` /
`.cursorrules` in a project the agent works from, to your global
persona in `~/.hermes/SOUL.md`, or as a named preset under
`agent.personalities` in `~/.hermes/config.yaml` (switchable per session
via `/personality`).

The mechanic the agent has to use is simple: render the file to an
absolute path (e.g. `~/.hermes/cache/scratch/q3-revenue.png`) and mention that path as
plain text in the reply. The gateway does the rest. Paths inside
fenced code blocks or backticks are ignored so code samples are never
mutilated.

## Kanban: artifacts ride completion notifications

If you use Hermes' kanban multi-agent workflow, workers can attach
deliverable files to their `kanban_complete` call:

```python
kanban_complete(
    summary="rendered Q3 revenue chart and report",
    artifacts=[
        "~/.hermes/cache/scratch/q3-revenue.png",
        "~/.hermes/cache/scratch/q3-report.pdf",
    ],
)
```

When the gateway notifier delivers the "task completed" message to whoever
subscribed to the task in Slack/Telegram/etc., it also uploads each artifact
as a native attachment to that chat. The human gets the deliverable and the
summary in one place.

Files that don't exist on disk when the notifier runs are silently skipped.

### Produce a Word document from an approved plan

Create a plan and attach the reference files. Use the attachment IDs returned on your board.
For example, if the brief has ID 1 and the optional template has ID 2:

```sh
hermes kanban create "Quarterly report plan" --completion-contract document-plan
hermes kanban attach PLAN_ID brief.pdf
hermes kanban attach PLAN_ID template.docx
hermes kanban request-review PLAN_ID --summary "Write a two-page report for operations using the attached brief and template. Include the approved dates and an exceptions table." \
  --metadata '{"document":{"source_attachment_ids":[1],"template_attachment_id":2}}'
```

For an official company document, attach the approved DOCX or DOTX template and identify the
elements your organization requires in the plan's `document.form_policy`. For example:

```json
{
  "document": {
    "source_attachment_ids": [1],
    "template_attachment_id": 2,
    "form_policy": {
      "kind": "official",
      "required_elements": [
        {"part": "body", "type": "control", "value": "DocumentNumber"},
        {"part": "body", "type": "text", "value": "Approval record"},
        {"part": "footer", "type": "text", "value": "Internal use only"}
      ]
    }
  }
}
```

Use the Word content control's tag for an editable field. Use the complete paragraph text
for a fixed label, including a paragraph inside a table cell. Text matching is case-sensitive,
normalizes whitespace and spans formatting runs. The plan review checks the actual template.
Set `part` to `body`, `header`, or `footer`. For a header or footer, the element must appear
in at least one matching part referenced by a document section. A matching label elsewhere in
the package does not satisfy the requirement.
Production inherits the signed requirements and template version. The same elements must be
present in the submitted DOCX both at handoff and at final sign-off. `document-status` shows
the signed element list. Layout and field values still need review. Cards without a form
policy continue to use their existing handoff requirements.

For files in a local project folder (including a locally synchronized OneDrive or SharePoint
folder), you can locate and capture a reference before submitting the plan:

```sh
hermes kanban find-document-sources "/projects/operations" "quarterly brief"
hermes kanban import-document-source PLAN_ID "/projects/operations" "Quarterly/brief.pdf"
```

Search matches all query words in the relative path and reports file size and modification time.
It skips hidden entries and linked directories. Import reads the selected file, applies attachment
privacy checks, and returns its attachment ID, original file URI, byte size, and SHA-256. Use
that ID for a source or template in the plan metadata. Importing a newer version creates another
attachment. Repeating an import of an intact copy reuses its ID. The signed handoff includes
the source receipt. Production uses the captured board copy if the original project file later changes.

To search Microsoft 365 directly, pipe a delegated Microsoft Graph token from your sign-in
session to `hermes kanban find-drive-sources QUERY`. The default searches your OneDrive.
Use `--site SITE_ID` for a SharePoint site's default library or `--drive DRIVE_ID` for a
specific library. Results include the drive ID, item ID, filename, size, modification time,
and eTag. The signed-in user needs read access to the files. Microsoft lists `Files.Read` as
the least privileged delegated permission for the search. [Microsoft Graph drive search](https://learn.microsoft.com/en-us/graph/api/driveitem-search?view=graph-rest-1.0)

For example, in a shell with a signed-in Azure CLI account that has the required Graph permissions:

```sh
az account get-access-token --resource-type ms-graph --query accessToken -o tsv | hermes kanban find-drive-sources "quarterly brief" --site SITE_ID
az account get-access-token --resource-type ms-graph --query accessToken -o tsv | hermes kanban import-drive-source PLAN_ID DRIVE_ID ITEM_ID --etag "$SELECTED_ETAG"
```

Set `SELECTED_ETAG` to the exact value from the search result, including any quotes in the value.
Omitting `--etag` selects the current version. Import checks the drive item before and after
download and applies the same attachment privacy checks as local imports. The receipt records
the stable Graph item URI, eTag, and SHA-256. Use its attachment ID in the plan.

To check for changes in the original project files, run
`hermes kanban document-status PLAN_ID --source-directory "/projects/operations"`.
The report identifies each changed or missing source or template and lists the production cards,
output revisions, and project save receipts derived from the selected plan handoff. A source with
no captured origin, or outside the selected directory, is marked explicitly. The command exits
with a nonzero status if an input differs or the comparison is incomplete. Use `--review-event ID`
to compare against a specific past handoff. This check reads files and reports candidates for revision.

For remote originals, pipe a delegated Graph token to
`hermes kanban document-status PLAN_ID --check-drive-sources`. The report compares the current
drive item's eTag and size with its import receipt. Changed versions are flagged for review.
An inaccessible item is reported as unavailable with the HTTP status where available. A mixed
plan can use both `--check-drive-sources` and `--source-directory` in the same invocation.
These checks leave the signed snapshots and project copies in place.

**Outlook mail and calendar context.** Pipe a delegated Graph token on standard input for each
command below. Use `User.Read` to identify the signed-in mailbox, with `Mail.Read` for message
bodies or `Calendars.Read` for event descriptions. Use an offset or `Z` for both calendar bounds.

```sh
hermes kanban find-outlook-mail 'subject:quarterly'
hermes kanban find-outlook-meetings 2026-12-01T00:00:00Z 2027-01-01T00:00:00Z --subject quarterly
hermes kanban import-outlook-source PLAN_ID mail MAILBOX_ID ITEM_ID --change-key CHANGE_KEY
hermes kanban document-status PLAN_ID --check-outlook-sources
```

The first two commands list candidate revisions. Copy the mailbox ID, item ID and change key
from the selected result. Use `meeting` in place of `mail` to import a calendar occurrence.
The import saves a JSON attachment with the selected item's text and context. For a meeting,
this includes its organizer, scheduled times and cancellation state. For mail, it includes the
sender and received time. Attachments and linked content are excluded. Use the returned attachment
ID in the plan's source list. Later comparisons use the item's immutable ID and change key within
the original mailbox. [Microsoft Graph Outlook IDs](https://learn.microsoft.com/en-us/graph/outlook-immutable-id)

For a scheduled Teams meeting, list the available transcript segments and import the
selected segment before signing the plan. Each command below accepts a delegated work
or school Graph token on stdin. Use the same signed-in user for subsequent comparisons.

```sh
hermes kanban find-teams-transcripts MEETING_ID
hermes kanban import-teams-transcript PLAN_ID USER_ID MEETING_ID TRANSCRIPT_ID
hermes kanban document-status PLAN_ID --check-teams-sources
```

Use `find-teams-transcripts INVITATION_NUMBER --join-id` when you have the numeric
meeting ID from the invitation. Discovery returns the account and Graph meeting IDs
and the times of each segment. Select the segment for the intended occurrence.
Use its imported attachment ID in the plan's source list. The default text includes
timestamps without speaker names. For an attributed WebVTT copy, pass
`--representation attributed` when importing and use a tenant that permits attribution.
The receipt records the requested format and the content hash. Reopening a review with
`--check-teams-sources` reads the same format and reports whether the bytes changed or
became unavailable. Meeting statements are reference material for the producer and reviewer.
Read access requires `User.Read` and `OnlineMeetingTranscript.Read.All`. Invitation-number
lookup also requires `OnlineMeetings.Read`. [Microsoft Graph meeting lookup](https://learn.microsoft.com/en-us/graph/api/onlinemeeting-get?view=graph-rest-1.0) · [Transcript content and permissions](https://learn.microsoft.com/en-us/graph/api/calltranscript-get?view=graph-rest-1.0).

The operator inspects the plan with `hermes kanban completion-review PLAN_ID --fleet-id FLEET --key-id KEY`
and submits the signed decision with `hermes kanban approve-completion PLAN_ID` on standard input.
Then run `hermes kanban start-document PLAN_ID --assignee PROFILE` with a worker profile from your board.
The command checks the approved input files, creates a scratch task with the Microsoft Office skill, and
prints its task ID. Repeating the command for the same approval returns the same task ID. Omit the
assignee to leave the task unassigned.

The worker reads the approved references on the plan card, attaches the result to the production
card, and submits the output attachment ID for a separate review. For example:

```sh
hermes kanban attach PRODUCTION_ID report.docx
hermes kanban request-review PRODUCTION_ID --summary "Reviewed the report against the approved dates and exceptions." \
  --metadata '{"document":{"output_attachment_id":3}}'
```

At submission and at signed completion Hermes compares the original source and template files with
the plan approval. Use `hermes kanban document-status PRODUCTION_ID` to see the plan receipt,
the card that owns each file, and whether the saved bytes still match.

**Page layout evidence.** In the plan handoff, set `metadata.document.render_engine` to
`word` for desktop Microsoft Word on Windows or `libreoffice` for Writer. This binds the
renderer choice to the signed plan. The producer runs the Office skill's `docx_render.py` on
the saved DOCX, inspects the page images and attaches both `preview.pdf` and `render.json`
to the production card. For example, if the output is attachment 3, the preview is 4, and
the receipt is 5, use the following review metadata:

```json
{"document":{"output_attachment_id":3,"render":{"pdf_attachment_id":4,"receipt_attachment_id":5}}}
```

Hermes compares the receipt's DOCX and PDF hashes to the board copies at handoff and signed
completion. The receipt records the engine version and page count reported by the renderer.
The reviewer can open the referenced PDF and record visual findings by page. Plans without
a required renderer can include the same evidence voluntarily.

For a proposal or project plan with a purpose-specific layout, record the intended audience
and design outcome in the plan. Select the renderer that will produce the preview:

```json
{"document":{"source_attachment_ids":[1],"form_policy":{"kind":"purpose-designed","design_brief":"Let an operations lead compare three rollout options and their staffing needs at a glance."},"render_engine":"word"}}
```

Inspect the rendered pages against the signed brief. Submit a concrete visual observation
and the page numbers supporting it alongside the DOCX and the two render attachments:

```json
{"document":{"output_attachment_id":3,"render":{"pdf_attachment_id":4,"receipt_attachment_id":5},"design_review":{"pages":[2],"finding":"Page 2 aligns the three options in columns with staffing on the same row."}}}
```

The signing payload binds the observation to the rendered revision. Page references must fall
within the renderer's reported range. The reviewer judges whether the observed result serves the brief.

### Independent review for important customer documents

Select the quality route in the plan handoff before signing. For example, with a reviewer profile
named `editor` and a brief on attachment 1, supply this review metadata:

```json
{"document":{"source_attachment_ids":[1],"importance":"important-customer","reviewer_profile":"editor"}}
```

Assign production to a different profile. On each handoff from the claimed production run,
Hermes creates a separate review task for the designated profile and pins it to that handoff
and output hash. Run `hermes kanban document-status PRODUCTION_ID` to see the review task ID.
Ordinary plans retain the existing producer review and operator sign-off.

The independent reviewer opens the output, compares it with the signed plan and sources,
and completes the assigned review task from its worker run. The task specifies the metadata
format for six findings: accuracy, requirements coverage, editability, Office compatibility,
design, and the amount of rework left for the user. Each finding includes a status and evidence.
An issue or an unassessed item requires revision. Hermes sends the findings back to the
producer as a card comment and reopens production. Submitting the next revision creates a
fresh independent review. An accepted report becomes part of the operator's signing payload.
Use `document-status PRODUCTION_ID --review-event ID` to see the decision for an earlier handoff.

### Review a saved Word document

Create the document task with `hermes kanban create "Prepare report" --completion-contract document-docx`.
Use `hermes kanban attach TASK_ID FILE` to attach the source materials, any template, and the saved
DOCX. Each attachment has an ID on that card. Submit the review with the IDs from your board, for example

```sh
hermes kanban request-review TASK_ID --summary "Checked dates and quotations against the brief" \
  --metadata '{"document":{"output_attachment_id":3,"source_attachment_ids":[1],"template_attachment_id":2}}'
```

The template ID is optional. Hermes reopens the saved Word package and records the size and SHA-256
of the output, its sources, and its template in the review run. The operator uses the existing
`completion-review` and signed `approve-completion` commands. A change to any referenced file after
submission requires a new review handoff. The package check covers the Word main part and body.
The reviewer records content accuracy and layout findings in the handoff summary.

Run `hermes kanban document-status TASK_ID` to compare the output and each input with the
submitted SHA-256 values. It returns JSON with the review run, any recorded approval event,
and each file's current status. The command exits with a nonzero status if a file changed or
could not be reopened. Pass `--review-event ID` to inspect an earlier handoff.

To file approved documents by customer, project and document type, include
`"filing": {"customer": "Contoso", "project": "Renewal", "document_type": "proposal"}`
in the plan's `metadata.document`. Production inherits this classification and the plan's tenant.
For a standalone production card, provide the classification in its own review.
In the operator profile's `config.yaml`, map the classification to an existing directory:

```yaml
kanban:
  document_routes:
    - tenant: sales
      customer: Contoso
      project: Renewal
      document_type: proposal
      directory: 'C:\Projects\Contoso\Renewal\Proposals'
```

Use `tenant: null` for a card without a tenant. Run
`hermes kanban save-document TASK_ID --project-route` after approval. Exactly one route
must match all four values. A locally synced OneDrive or SharePoint project folder can be used
if it is accessible to the Hermes host. The receipt confirms the local file and lists its URI.

Use `--versioned` with either destination mode to keep each approved final DOCX under a name
containing its review event ID and full content digest. Successive approvals can share a folder
even when the producer submits the same original filename. Inspect a particular final copy with
`hermes kanban document-status TASK_ID --review-event ID --saved-directory DIRECTORY --versioned`.

To track a working draft, attach its DOCX to the open production card and run
`hermes kanban record-document-draft TASK_ID ATTACHMENT_ID`. Use a new attachment for each
revision you intend to keep. `hermes kanban document-history TASK_ID` lists these drafts,
submitted reviews, signed finals and project save receipts in event order. It works before
the first review. Drafts stay on the card until a version is reviewed, approved and explicitly saved.

To reopen a project copy from its receipt, run
`hermes kanban document-status TASK_ID --saved-event SAVE_EVENT_ID` on the host with the saved
folder. Use the ID returned by `save-document`, the saved entry's event ID in `document-history`,
or `save_event_id` in `document-status`. This checks the review and file URI recorded at the
time of saving, even if the configured project directory or the latest review has since changed.

Find signed plans and handoffs for a project with
`hermes kanban find-project-documents Contoso Renewal --tenant sales --query "proposal"`.
Results contain the last signed classification, approval time and current card state, the
attachment versions and the recorded source locations and revision metadata. Use
`--document-type` to narrow the result. A live source freshness check can be requested on
the selected card with `document-status`. The search reads the selected board directly.

To search the text of signed Word documents, run
`hermes kanban search-project-passages Contoso Renewal "payment terms" --tenant sales`.
In chat, ask Adele to find a passage in a named customer project. The search checks each
retained attachment against its signed revision before reading its paragraphs. Results
identify the approval, attachment, filename, SHA-256 and one-based paragraph number.
All words must appear in the same paragraph. Each matching card returns up to five excerpts.
Use `--before` with the returned `next_before` value for the next page. The search covers
completed cards and their approved source plans and reports unavailable or changed inputs.
By default it reads local board copies on demand.

To reuse a search result in another plan, select the exact excerpt and ask Adele to cite it on the
open plan. The operator CLI accepts the same selection:

```sh
hermes kanban cite-project-passage PLAN CUSTOMER PROJECT SOURCE_CARD --tenant TENANT \
  --approval-event-id APPROVAL --attachment-id FILE_ID --sha256 FILE_SHA --paragraph N --excerpt "selected words"
```

Include the returned attachment ID in the plan's `source_attachment_ids` and use the same tenant,
customer and project for its filing. The attachment contains the selected text and its attribution.
When producing the Word document, include that attribution in the quote paragraph or the next
paragraph. Review checks the signed source version and the actual Word text. `document-status`
reports the current state of each citation. A changed source or a withdrawn approval requires
review before publishing a new copy.
`document-dependents` on the source card lists signed plans and outputs using its selected paragraphs,
including the approval and paragraph number even when the source file has no registered external copy.

The Office generators can insert the quote and attribution directly. In a `docx_create.py` specification,
add a block with `"type": "project-citation"`, the citation attachment's local `path` and its plan
`sha256`. For a template, put a token such as `{{terms}}` in its own body paragraph and add
`--project-citation terms FILE SHA256` to `docx_template.py`. Use the digest of the imported text
attachment here. With `--authoring-receipt`, the handoff also binds that generator input to the signed plan.

Run `hermes kanban prepare-project-search CUSTOMER PROJECT --tenant TENANT` to prepare
that project's signed Word files for repeated substring searches. The command processes one
page of existing approvals. Pass the returned `next_before` as `--before` for the next page.
Future document approvals in that project also prepare their own Word attachments.
Preparation stores a salted bitmap of three-character sequences for each file revision.
It can skip files that cannot contain a query. A possible match still requires reading the
current file and checking its signed hash before showing any text. Short searches and files
outside the preparation limits use the ordinary search path.

Removing an attachment or archiving, reopening or deleting its card clears its prepared data.
Use `prepare-project-search CUSTOMER PROJECT --tenant TENANT --forget` to clear the project's
filters and turn off automatic preparation. Its signed documents remain available for ordinary search.
Hermes backup and restore also clear the filters and project opt-ins from transferred boards.
Enable preparation again on the destination board to rebuild them from its retained documents.

To find other signed handoffs that may need updating, run
`hermes kanban document-dependents PRODUCTION_ID --tenant sales`. It matches cited source
locations to recorded project saves, including earlier final copies. Use
`--source-attachment ID` on a signed plan or production card to find other cards citing the
same imported source. Results identify matches by provider item identity or local file URI
within the signed customer and project. They distinguish identical bytes from another
revision at that source. A zero `traceable_origins` count means the board has no recorded
location it can use for that reference. This lookup does not contact the source service.

For a DOCX synced to OneDrive or SharePoint, select a drive item from `find-drive-sources`
and a local save event from `document-status`. Configure `kanban.document_copy_organizations`
for a board tenant alias, or use the Microsoft Entra organization GUID as the tenant. Using
the existing delegated Graph token pipe, run
`hermes kanban link-document-copy PRODUCTION_ID DRIVE_ID ITEM_ID --etag ETAG --saved-event ID --tenant TENANT`.
The command reopens the local signed publication and downloads the selected revision for a
byte comparison. It records the item identity, eTag, organization and matched SHA-256.
The files remain at their original locations.

`document-dependents` also finds project handoffs that cited the verified drive item.
`document-status --check-drive-sources` compares the linked revision with the current
drive item. A later eTag change flags that copy for review even when its filename is unchanged.

New document reviews include a `production_recipe`. A selected DOCX or DOTX template uses
`docx_template.py`. With other reference materials, `docx_create.py` builds the editable
document from structured content. When the plan requires Word or LibreOffice rendering,
the recipe records that tool and its host requirement. The production card inherits the
signed selection. Inspect `document-status` for the planned tools and reasons and the
separate render receipt for the submitted result.

With the Kanban toolset enabled, the orchestrator can read the plan with
`kanban_document_status` and pass its exact `approval_event_id`, plan ID and producer
profile to `kanban_start_document`. Retrying the same approval returns the existing production
card. A worker can inspect its own document, the signed plan for its production assignment,
or the production review named in its independent quality assignment.

To authorize the orchestrator to save the finished DOCX, include
`"project_publication": "versioned"` (or `"original"`) in the production handoff's
`metadata.document`. The review records the configured project's directory URI, filename
rule and final content hash. After the operator signs that review, `kanban_publish_document`
accepts its task ID, tenant and approval event ID. It checks the current route against the
signed destination, checks the DOCX bytes and returns the save event ID. A retry for an
already recorded copy returns the prior receipt. A different file at the destination is
preserved. The operator can still select a directory directly using the CLI.

New approval events also retain a digest of the document handoff verified during signing.
`document-status` compares it before exposing recorded files or publication details and
reports `changed` if the card identity, tenant, title, submitted summary or metadata differs.
Earlier approvals report `not_recorded` for this additional check.

To review an existing Word document, import it onto a plan and run
`hermes kanban document-paragraphs PLAN_ID ATTACHMENT_ID`. It lists paragraph numbers in
Word main-body XML order (including tables), styles and the source hash. Add `--excerpts`
to read short local excerpts. Use `--sha256 HASH` on subsequent pages to pin the version.
Submit `metadata.document.source_review` in this form:

```json
{"source_attachment_id": 17, "source_sha256": "<source SHA-256>", "findings": [
  {"category": "omission", "paragraph": 5, "observation": "The renewal date is missing.",
   "requested_change": "Add the date agreed in the signed amendment."}
]}
```

Categories are accuracy, omission, structure and design. Use a null paragraph for a
document-wide finding. Approval binds the numbered findings to the source revision.
On the production card, submit `metadata.document.revision_review.output_sha256` and
a `responses` list. For every finding include its `number`, a `decision` of applied,
retained or unresolved, and a `note` giving the resulting location or reason. The operator
can read these responses in `document-status` before signing the final DOCX.

For a reproducible handoff, set `metadata.document.require_authoring_receipt` to `true` on
the plan. Run the selected script with `--authoring-receipt` and save its JSON stdout.
The receipt lists the generator's SHA-256, python-docx version and the hashes and sizes
of the exact input and output bytes. Source paths and document contents are omitted.
Attach the receipt and the generator inputs that are not already pinned on the plan.
In `metadata.document.authoring` set `receipt_attachment_id` and `input_attachment_ids`
to their attachment IDs. A template receipt must match the plan's Word template.
If the producer edited the generated DOCX, also attach the original generated file and set
`generated_attachment_id`. The normal output attachment is the final edited version.
`document-status` reopens the attachments and reports whether the generated bytes match
the final handoff. Older plans can submit this evidence voluntarily.

For a new standard plan the producer reopens the output and reports
`metadata.document.self_review` with the submitted DOCX's `output_sha256` and three lists.
`checks` records concrete observations, `changes` describes revisions since the last
handoff, and `remaining_issues` identifies what the operator should consider before signing.
Use an empty list if there are no changes or issues to report. The report is bound to the
output version. On important customer work, the independent reviewer's verdict and findings
also appear in `document-history` beside the submission they assessed.

After signed completion, run `hermes kanban save-document TASK_ID DIRECTORY` to place the reviewed
DOCX in an existing project folder under its attachment filename. Hermes reopens the board copy,
compares it with the approved version, and checks the saved bytes before returning a JSON receipt
with the file URI, SHA-256, size, attachment ID, and review and approval event IDs. An existing
identical copy can be reused. A different file with the same name stops the save.

`document-status` lists the receipts for the selected review in `saved_copies`. To check the
file in the project folder today, run `hermes kanban document-status TASK_ID --saved-directory DIRECTORY`.
This read-only check ties the destination to the selected review's approval and save receipt.
It compares the file size and SHA-256 and reopens the Word body for a matching copy.
The `project_copy.status` field reports `match`, `changed`, `missing`, or `unavailable`.
An unsigned handoff reports `awaiting_approval`. A folder with no matching save receipt
reports `not_saved`. Each result other than `match` sets a nonzero exit status.
Add `--review-event ID` to inspect an earlier handoff. To restore a missing copy, run
`save-document` for the signed document and destination folder.

### Prepare a document from personal work

For recurring topics, configure `kanban.learn_research_topics` for the relevant profile,
board and tenant. Each topic has local `title_terms`, a `label`, an explicitly public
`public_query` and a `days` lookahead window. The Gateway checks every five minutes for
an open, personally owned, sourced commitment whose title contains all the terms and whose
deadline is inside the window. It sends the configured query to Microsoft Learn and reads
up to two official articles. The task title, tenant and source material stay on the board.
Learn search requires the Hermes MCP extra.

The work briefing shows the research state, canonical article links, short excerpts and
observed revisions under `official_research`. Successful results are shared across matching
work in scope for a day. A service failure is retried after an hour. A paused Gateway defers
research. To process the next eligible topic locally, use
`hermes kanban refresh-work-research --tenant TENANT`. After preparing the work's document plan,
`hermes kanban attach-work-research WORK_ID PLAN_ID --tenant TENANT --topic-id TOPIC_ID --revision REVISION`
attaches the selected findings as a source for plan approval. Removing the topic from config
stops new requests and removes it from subsequent work briefings.
Board garbage collection removes revoked topics and briefs with no upcoming matching work.
The research cache and its pending requests are omitted from transferred boards. Research
already attached to a signed document remains a versioned source. Use
`document-status TASK_ID --check-research-sources` to compare the selected articles with
their published revisions and identify document outputs affected by changed sources.

`hermes kanban work-brief --tenant TENANT` includes a `document_suggestion` on eligible
commitments whose titles explicitly call for drafting a report, proposal or meeting minutes
in Korean or English. Pick the commitment and its proposal ID, then run
`hermes kanban prepare-work-document TASK_ID --tenant TENANT --proposal PROPOSAL_ID`.
In chat, select the proposal from the personal work briefing to use the same operation.

The receipt identifies the new document plan and its editable JSON outline. It contains the
task, known deadline, source passages and document sections. Reusing the same selection
returns the same plan. A revised source or deadline requires a fresh briefing to prepare a
new revision. The briefing links the existing plan and labels it `prepared` or
`source_revised`. Preparing a revised plan keeps a reference to its predecessor.
Use the existing signed plan, production review and publication flow for the DOCX.
After submission, `document-status` on the plan or its production card compares the captured
commitment with the current board. `work_source_status` distinguishes an unchanged revision,
a changed title, deadline or source, and a commitment unavailable to the current profile.

### Include a recorded test result in a Word report

Configure an existing runner output directory under `kanban.test_evidence_directories` for the
specific profile, board, tenant and environment. Give the test runner write access and Hermes
read access. Use a directory where the runner publishes completed reports. The report writer
is the source of the outcome.

```sh
hermes kanban import-test-evidence PLAN_ID qa run-48/junit.xml \
  --classname Appointments --case reschedule --capture run-48/reschedule.png
```

Choose an existing UTF-8 JUnit report and an exact case. Import reads its recorded outcome and
never starts the runner. Omit `--capture` for a result alone. For a capture, the runner must set
the selected testcase's `properties/property` named `adele_capture_sha256` to the lowercase
SHA-256 of that PNG in its `value` attribute. The board stores the one case summary, the report's
location and hash, and the explicitly selected image. The full XML and its logs stay in the
runner directory.

Add the returned outcome and optional capture attachment IDs to the plan's
`source_attachment_ids`. After plan approval, read `verification_evidence` with
`document-status`. Put each exact caption in a paragraph and embed the selected PNG there
or in the paragraph immediately before or after it. Production review checks these against
the submitted DOCX. The recorded caption distinguishes passed, failed, error and skipped.
To check whether the runner files still match the signed inputs, use
`hermes kanban document-status TASK_ID --check-test-sources`. It checks the report and PNG
separately using the current environment configuration. Earlier captures with no recorded
file location report `location_unknown`.

## Connecting more services with MCP

Beyond the artifact-delivery pipeline, the agent can reach into other
services via MCP (Model Context Protocol). The MCP ecosystem ships
community servers for most popular tools — install whichever you need:

| Service | What it unlocks |
|---|---|
| **Notion** | Read/write Notion pages, databases, query workspace |
| **GitHub** | Issues, PRs, comments, repo search beyond the gh CLI |
| **Linear** | Tickets, projects, cycles |
| **Slack** | Workspace-wide search, read other channels |
| **Gmail** | Inbox triage, send mail, label management |
| **Salesforce** | Leads, opportunities, account data |
| **Snowflake / BigQuery** | SQL against data warehouses |
| **Google Drive** | File search, contents, share management |

Install MCP servers via `~/.hermes/config.yaml` under the `mcp_servers`
section. See [MCP integration](./mcp.md) for the full setup guide.

## Comparison to Perplexity Computer in Slack

Perplexity Computer's Slack integration is built around the same idea:
the agent generates a deliverable (chart, PDF, slide deck) and posts it
back into the thread as a native attachment. Hermes Agent's deliverable
mode provides the same user-facing pattern locally:

- Generation happens in the user's own venv / sandbox (no remote tenant).
- Files land in the chat via the same Slack `files.uploadV2` API.
- Connector breadth comes via MCP rather than a curated catalog of 400
  hosted integrations — install the ones you actually use.

OAuth tokens stay on the user's machine in `auth.json` / `.env`. No hosted
token storage. No multi-tenant microVM. Same end result.
