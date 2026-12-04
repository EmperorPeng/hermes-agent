---
sidebar_position: 8
title: "Backup & Transfer"
description: "Back up your whole agent, or replace a Hermes Cloud agent with it, from Settings"
---

# Backup & Transfer

**Settings ▸ Backup & Transfer** in Hermes Desktop (and the Webapp) does two things:

- **Back up** saves your whole agent to one file.
- **Transfer to Hermes Cloud** replaces one of your Hermes Cloud agents with this agent. You can undo it.

On a Webapp that Hermes Cloud itself serves, the section is called **Backup** and has only the backup. That tab already is a cloud agent.

## Back up

**Back up** runs [`hermes backup`](../reference/cli-commands.md#hermes-backup) on the agent Settings is showing, then asks where to save the zip. The zip holds the whole Hermes home: every profile, memory, persona, skills, conversations, scheduled jobs, settings, and your keys and logins (`.env`, `auth.json`). Keep it private. To restore it, run `hermes import <zip>`.

When restoring `state.db` over an existing profile, Hermes carries forward the destination database's permanent session deletion records. It removes matching sessions owned by that profile and their messages from a staging copy before publishing the database. Restore stops if a matching session has unsettled work, the snapshot cannot apply the deletion, or ownership is ambiguous. The original backup stays available. On a fresh device, supply a separate deletion ledger to carry forward deletions made since a selected backup. Separate files in a whole-home backup have their own restore paths.

### Back up selected profile data

`hermes -p work backup --include memory --include persona -o work-notes.zip` archives the selected profile's available `MEMORY.md` and `USER.md` files (including legacy root locations) and its `SOUL.md`. Use `--include session-store` for the whole profile `state.db`, including all sessions and other records in that database. A selected group must contain at least one file. If a requested file cannot be read, the command leaves any previous output archive in place.

Restore with `hermes -p work import work-notes.zip`. The import checks every member against the declared groups and prompts before replacing selected files. Automatically named archives use a separate retention series for each profile and combination of groups. These ZIP files are unencrypted unless you supply an age recipient.

### Encrypt a selected backup

Install the `age` CLI on the backup and recovery machines. To create a native X25519 identity, use `age-keygen -o hermes-identity.txt`. Keep the identity file in a separate secure location and use its public `age1…` recipient on the backup machine. [Official age manual](https://github.com/FiloSottile/age/blob/main/doc/age.1.ronn)

```sh
hermes -p work backup --include memory --include session-store --recipient "$AGE_RECIPIENT" -o work.zip.age
hermes -p work import work.zip.age --identity /path/to/hermes-identity.txt
```

Hermes streams the ZIP into age and publishes the encrypted file after age finishes successfully. When backing up `state.db`, a private staging directory under the operating system's temporary directory holds the plaintext SQLite snapshot. During restore a temporary file holds the decrypted ZIP until the import finishes. Set the system temporary directory to a private local volume with space for these files. Restore begins after age verifies the complete ciphertext. Automatically named encrypted backups rotate separately for each recipient.

### Save an encrypted backup to personal OneDrive

On Windows or WSL, select the personal OneDrive destination explicitly:

```sh
hermes -p work backup --include memory --include persona --recipient "$AGE_RECIPIENT" --personal-onedrive
```

Hermes reads the Windows user's OneDrive account registrations. It requires an existing personal sync folder, checks it against the registered business folders, and stops if the destination is unavailable, redirected or ambiguous. WSL uses Windows PowerShell through interop at the standard Windows mount and stages the archive on a local ext4 or tmpfs `/tmp`.

The Windows helper writes the completed ciphertext to a temporary file in the personal sync root, checks its length, then renames it to a new `.zip.age` filename. Success confirms the local file is in place. The OneDrive client handles upload and reports cloud sync status. This destination retains each archive. Restore a locally available copy with `hermes import <archive.zip.age> --identity <key-file>`.

### Restore an older session backup on a new device

Keep the encrypted session backup. After deleting sessions on the original device, export its permanent deletion records to a separate encrypted file. For example, on the original device run the first command when taking the session backup and the second after the deletions:

```sh
hermes -p work backup --include session-store --recipient "$AGE_RECIPIENT" -o sessions.zip.age
hermes -p work backup --include deletion-ledger --recipient "$AGE_RECIPIENT" -o deletions.zip.age
```

On the recovery device, use the latest ledger you trust from that store and an identity file that can decrypt both archives:

```sh
hermes -p work import sessions.zip.age --deletions-from deletions.zip.age --identity hermes-identity.txt
```

Hermes matches the SQLite store identifier before applying the records to a staging copy. A different identifier or a backup predating store identifiers stops the import before it replaces selected files. Export a new ledger after further deletions or retention sweeps.

The ledger includes permanent session deletions. Starting with this version, pruning an ended CLI conversation also records a fingerprint of its store, session ID and start time. Restoring a matching generation removes its messages, including indexed text and stored compaction summaries, before the database becomes visible. A later conversation that reused the ID with a different start time remains eligible for restore. Same-profile restore uses the local records automatically. New-device recovery requires a ledger exported after the prune.

An export with CLI retention fingerprints uses ledger format v2. Older v1 ledgers still restore their permanent deletions. Prunes that took place before fingerprints were recorded and other sources' temporary sweep records are outside this CLI retention coverage.

### Restore curated memory after forgetting an entry

Deleting or replacing a whole entry through `hermes memory manage` or the built-in memory tool records a fingerprint for that profile and file. A same-profile ZIP import checks the destination's records before publishing `MEMORY.md` or `USER.md`, including legacy root filenames. Other entries in the archive can still be restored. Deliberately adding the same text back through the memory tool clears its old deletion record.

For a new device, make the original encrypted backup with both `--include session-store` and `--include memory`. After changing the notes on the original device, export a new encrypted `deletion-ledger`. Import the combined backup with that ledger using `--deletions-from` as above. The session store identifies the source profile. A ledger with file-memory fingerprints uses format v3.

Matching covers the exact normalized entry in its original memory target. Earlier deletions, direct filesystem edits, paraphrases, historical conversation copies and third-party provider stores have no such file-memory record.

### Inspect restore protection for a profile

```sh
hermes -p work memory retention-status
hermes -p work memory retention-status --compare-ledger deletions.zip.age --identity hermes-identity.txt --json
```

The first command reports current entry counts in agent notes and the user profile,
retired entry counts, permanent session deletions, and pruned CLI session generations.
It also shows the profile's ended-session auto-prune setting and inactivity threshold
alongside the design targets of one year for conversations and five years for long-term
memory. Each built-in memory target reports counts for dated entries, unknown ages
and entries eligible for pruning. A new entry saved through the memory tool has a
UTC first-write date. Editing it preserves that date. Older entries and imported
entries without local date evidence keep an unknown age.

When the built-in memory store loads, it prunes dated entries on or after their
fifth calendar anniversary before building the prompt. A 29 February entry is due
on 28 February of the fifth year. To inspect or apply this policy without opening
a chat, use `hermes memory prune --dry-run` or `hermes memory prune`. Add
`--target user` to limit the command to the user profile. Pruning records the same
restore evidence as an explicit removal. Re-adding removed text through the tool
starts a new retention period.

For a device replacement, include `memory` in the encrypted selected-profile
backup. The backup captures the observed dates for `memories/MEMORY.md` and
`memories/USER.md` with their exact file snapshots. On import the destination
checks the file digest, applies deletion records, and transfers dates for newly
restored entries. Matching entries already present keep their local dates,
including unknown ages. The five-year prune runs under the memory file lock
as part of restoring a dated snapshot.

The standalone v3 ledger still carries completed retirements. To bring later
deletions forward as well, select both `memory` and `session-store` when making
the encrypted data backup, then use `--deletions-from` with the matching ledger
when importing it. Older backups, plaintext backups, legacy root filenames and
entries without observed dates do not supply a first-write date. Hermes versions
predating dated memory backups can reject a selection containing date metadata.

The optional comparison decrypts the specified standalone ledger locally and checks
its store identity. It reports how many records appear only in the current evidence
or only in the supplied ledger. For example, an older ledger may lack a recent deletion,
or still include an entry deliberately added back. A scope change on a permanent session
record also appears as a difference. Unreadable evidence is marked unavailable.

These commands print counts without entry text, session IDs or fingerprints. A match
compares recorded evidence only. It cannot establish whether another archive contains
a copy, whether a sync service uploaded it, or whether a restore was performed.

## Transfer to Hermes Cloud

1. Sign in to Nous Portal if the section asks you to. It then lists your Hermes Cloud agents.
2. Pick the agent to replace.
3. Read what gets replaced and what the agent keeps, tick **I understand this replaces &lt;agent&gt;**, and click **Replace &lt;agent&gt;**.

Hermes checks that the cloud agent can receive a transfer (one older than this feature says it needs a Hermes update), backs up this agent, copies the backup to the cloud agent a few megabytes at a time, and the cloud agent restores it with `hermes import --keep-host --messaging-off`. Once its gateway has finished what it was doing, and before it changes anything, the cloud agent backs itself up. That backup is the undo point. **Cancel** is there while backing up and copying; once the restore has started it cannot be stopped, so the button goes away.

**What comes over:** memory, persona (SOUL.md), skills, conversations, scheduled jobs, every profile, settings, and your API keys and logins (other than Nous Portal). It replaces the agent: what the backup does not have is removed. A profile only the cloud agent has stays as it is. Never removed: the cloud agent's workspace and its own dotfiles (`.ssh`, `.gitconfig`, `.config`).

**What the cloud agent keeps:** its Nous Portal sign-in, its model and provider, its Hermes Cloud tools (web, images, voice), its dashboard sign-in, and its scheduler settings. Hermes Cloud set these up, and they already work there.

**Messaging bots** (Telegram, Discord, Slack…) come over with their tokens, allowlists and settings, but switched off on the cloud agent: a bot token can only be used by one running Hermes at a time, so this computer keeps answering. The done screen names the bots that came over switched off. When you're ready, switch each one over on the **Messaging** page: off on this computer, on for the cloud agent. Undo puts the cloud agent's own bots back as they were.

**Undo** on the done screen restores the cloud agent from its undo point, and removes what the transfer added. If a transfer fails part-way, the error screen offers **Undo** as well as **Retry**; Undo always uses the first undo point, taken before anything changed. **Start again** goes back to the agent list.

**Signing in from the Webapp:** the Webapp uses this install's own Nous Portal sign-in (Settings ▸ Providers). If the browser is on another computer, the sign-in to the cloud agent ends on an address that computer can't open; paste that address into the field the section shows to finish.

**New cloud agent** opens Nous Portal, where you create one. Hermes Desktop cannot create agents yet.

## From the command line

```bash
hermes backup -o my-agent.zip                 # on this computer
# copy my-agent.zip to the cloud agent, then on it:
hermes import my-agent.zip --keep-host        # prints the undo point
hermes import <undo point> --force --keep-host   # undo
```

[`hermes import --keep-host`](../reference/cli-commands.md#--keep-host-replace-an-agent-but-keep-its-hosts-setup) lists exactly what it keeps.
