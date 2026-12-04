#!/usr/bin/env python3
"""Shared handlers for the /memory and /skills write-approval subcommands."""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Optional

from approval import staged_intent
from approval import write_approval as wa

logger = logging.getLogger(__name__)

def _fmt_state(subsystem: str) -> str:
    on = wa.write_approval_enabled(subsystem)
    return f"{subsystem}.write_approval = {'on' if on else 'off'}"


def _fmt_pending_list(subsystem: str) -> str:
    records = wa.list_pending(subsystem)
    if not records:
        return f"No pending {subsystem} writes."
    lines = [f"Pending {subsystem} writes ({len(records)}):"]
    for r in records:
        origin = r.get("origin", "foreground")
        tag = " [auto]" if origin == "background_review" else ""
        lines.append(f"  {r['id']}{tag}  {r.get('summary', '')}")
        if subsystem == wa.MEMORY:
            lines.extend(f"      {line}" for line in _matched_entries(r["payload"]))
    lines.append("")
    lines.append(f"Review: /{subsystem} review <id>   Reject: /{subsystem} reject <id>")
    return "\n".join(lines)


def handle_pending_subcommand(
    subsystem: str, args: list[str], *, memory_store=None, set_mode_fn=None,
    reviewer: str | None = "local", review_limit: int | None = None,
) -> Optional[str]:
    """Dispatch a /memory or /skills write-approval subcommand.

    ``memory_store`` applies approved memory writes (CLI passes its live store; gateway a freshly
    loaded one); ``set_mode_fn`` persists the write_approval boolean. Returns text for the user,
    or None when the args are not a write-approval subcommand so the caller falls through to its
    other handling (e.g. /skills search).
    """
    if not args:
        return f"{_fmt_state(subsystem)}\n\n" + _fmt_pending_list(subsystem)
    sub, rest = args[0].lower(), args[1:]
    if sub == "pending":
        return _fmt_pending_list(subsystem)
    if sub in {"review", "diff", "approve", "apply", "reject", "deny", "drop"} and not reviewer:
        return "A signed-in user is required to review or apply a pending write."
    if sub in {"approve", "apply"}:
        return _approve(subsystem, rest, memory_store, reviewer)
    if sub in {"reject", "deny", "drop"}:
        return _reject(subsystem, rest)
    if sub == "review" or (sub == "diff" and subsystem == wa.SKILLS):
        return _review(subsystem, rest, memory_store, reviewer, review_limit)
    if sub in {"approval", "mode"}:  # 'mode' kept as a back-compat alias
        return _set_approval(subsystem, rest, set_mode_fn)
    return None  # not ours — caller handles


def _approve(subsystem: str, rest: list[str], memory_store, reviewer: str) -> str:
    if len(rest) != 1 or "." not in rest[0]:
        return f"Run /{subsystem} review <id> first, then /{subsystem} approve <review-reference>."
    if subsystem == wa.MEMORY and memory_store is None:
        return "The memory store is unavailable."
    try:
        rec, intent = staged_intent.claim(subsystem, rest[0], reviewer, read_pending=wa.get_pending)
    except staged_intent.StagedIntentError as exc:
        return str(exc)
    except (OSError, sqlite3.Error):
        logger.exception("Could not claim pending write approval")
        return "The write approval journal is unavailable."
    try:
        try:
            result = _apply_one(subsystem, rec, memory_store, intent)
        except staged_intent.StagedIntentError as exc:
            result = {"success": False, "error": str(exc)}
        if result.get("rollback_failed"):
            return "The write outcome is unknown. Check the target before recreating the proposal."
        applied = bool(result.get("success"))
        staged_intent.finish(subsystem, rec["id"], applied=applied)
    except Exception:
        logger.exception("Pending write %s has an unknown outcome", rec["id"])
        return "The write outcome is unknown. Check the target before recreating the proposal."
    if not applied:
        # The proposal remains visible for inspection. A new proposal is required for a retry.
        return f"Write {rec['id']} refused. {result.get('error', '')}"
    wa.discard_pending(subsystem, rec["id"])
    out = [f"Approved 1 {subsystem} write."]
    for kind, label in (
        ("replaced", "Overwrote entire entry"),
        ("patched", "Patched entry (previous text)"),
        ("removed", "Removed entry"),
    ):
        entries = _changed_entries(result, kind)
        if entries:
            out.extend([label, *(f"  {rec['id']}: {entry}" for entry in entries)])
    return "\n".join(out)


def _changed_entries(result: dict, kind: str) -> list[str]:
    """Full text of every entry a memory write changed, single-op or batch shape."""
    single = result.get(f"{kind}_entry")
    if kind == "patched" and single is None:
        single = result.get("patched_entry_before")
    batch = result.get(f"{kind}_entries") or {}
    return ([single] if single else []) + [batch[k] for k in sorted(batch, key=int)]


def _matched_entries(payload) -> list[str]:
    """The full entry each staged memory replace/remove is pinned to: the summary shows only
    the old_text search string, and approval applies to this entry, not to that search."""
    from tools.memory_tool import destructive_ops
    return [f"{op['action']}s entry: {op['matched_entry']}" if op.get("matched_entry")
            else f"{op['action']}: unpinned legacy target \u2014 reject and recreate before approving"
            for op in destructive_ops(payload)]


def _apply_one(subsystem: str, rec, memory_store, intent: staged_intent.ReviewedWrite):
    payload = rec["payload"]
    intent.require_current()
    if subsystem == wa.MEMORY:
        from tools.memory_tool import apply_memory_pending
        from tools.memory_history import proposal_source, write_source
        source = proposal_source(rec)
        if intent.observations:
            source["observations"] = intent.observations
        with memory_store.apply_review(payload.get("target"), intent), write_source(source):
            return apply_memory_pending(payload, memory_store)
    from tools.skill_manager_tool import apply_skill_pending, staged_skill_scope
    with staged_skill_scope(payload) as (base, _):
        if base != intent.base:
            raise staged_intent.StagedIntentError("The skill target changed after review.")
        intent.require_current()
        return json.loads(apply_skill_pending(
            payload, origin=rec.get("origin", "foreground"), before_write=intent.require_current))


def _reject(subsystem: str, rest: list[str]) -> str:
    if len(rest) != 1:
        return f"Usage: /{subsystem} reject <id> (or 'all')"
    target = rest[0]
    proposals = [rec["id"] for rec in wa.list_pending(subsystem)] if target.lower() == "all" else [target]
    count = 0
    blocked = []
    for proposal in proposals:
        try:
            count += staged_intent.reject(subsystem, proposal, discard_pending=wa.discard_pending)
        except staged_intent.StagedIntentError as exc:
            blocked.append(f"{proposal}: {exc}")
        except (OSError, sqlite3.Error):
            logger.exception("Could not reject pending write")
            blocked.append(f"{proposal}: The write approval journal is unavailable.")
    return "\n".join([f"Rejected {count} pending {subsystem} write(s).", *blocked])


def _review(subsystem, rest, memory_store, reviewer, review_limit):
    from agent.estop import FleetExecutionBlocked, open_fleet_execution_version
    from approval.context import _get_approval_timeout, format_approval_window
    if len(rest) != 1:
        return f"Usage: /{subsystem} review <id>"
    rec = wa.get_pending(subsystem, rest[0])
    if not rec:
        return f"No pending {subsystem} write with id '{rest[0]}'."
    if rec.get("privacy_blocked"):
        return rec["summary"]
    payload = rec["payload"]
    ready = True
    try:
        fleet_version = open_fleet_execution_version()
        ttl = _get_approval_timeout()
        if ttl <= 0:
            return "The configured approval window is closed."
        if subsystem == wa.MEMORY:
            target = payload.get("target")
            if memory_store is None or target not in {"memory", "user"}:
                return "The memory target is unavailable."
            path, base = memory_store.review_target(target)
            paths, preview = [path], ""
            if target == "user" and rec.get("origin") == "background_review":
                preview = ("\n\nThis conversation review proposes a change to your standing profile. "
                           f"If it applies only to the original task, use /memory reject {rec['id']}.")
                if formation := payload.get("formation"):
                    from approval.preference_formation import review_summary
                    from hermes_constants import get_hermes_home
                    ready, evidence = review_summary(str(get_hermes_home().resolve()), base, formation)
                    preview += "\n" + evidence
        else:
            from tools.skill_manager_tool import staged_skill_scope
            with staged_skill_scope(payload) as (base, paths):
                preview = "\n\n" + wa.skill_pending_diff(rec)
        details = json.dumps({k: v for k, v in payload.items() if k != "formation"}, indent=2, ensure_ascii=False)
        body = "\n".join([f"Pending {subsystem} write {rec['id']}", *paths, "", details]) + preview
        if review_limit is not None and len(body) + 200 > review_limit:
            return f"Open the full proposal from the local Hermes CLI with /{subsystem} review {rec['id']}."
        if subsystem == wa.MEMORY and payload.get("formation") and not ready:
            return body + "\nWaiting for repeated observations. You can make an explicit correction with hermes memory manage --target user."
        reference = staged_intent.issue(
            subsystem, rec, reviewer, base, fleet_version, ttl, read_pending=wa.get_pending)
        return f"{body}\n\nApprove within {format_approval_window(ttl)} with /{subsystem} approve {reference}"
    except (FleetExecutionBlocked, staged_intent.StagedIntentError) as exc:
        return str(exc)
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
        logger.exception("Could not prepare review for pending %s write", subsystem)
        return "The complete proposal or approval journal could not be read."


_APPROVAL_VALUES = {
    **dict.fromkeys(("on", "true", "yes", "1", "enable", "enabled"), True),
    **dict.fromkeys(("off", "false", "no", "0", "disable", "disabled"), False)}


def _set_approval(subsystem: str, rest: list[str], set_mode_fn) -> str:
    """Turn the approval gate on/off for a subsystem."""
    if not rest:
        return (f"{_fmt_state(subsystem)}\n"
                f"Set with: /{subsystem} approval <on|off>")
    arg = rest[0].strip().lower()
    enabled = _APPROVAL_VALUES.get(arg)
    if enabled is None:
        return f"Invalid value '{arg}'. Use: on or off."
    if set_mode_fn is None:
        val = "true" if enabled else "false"
        return (f"To change the {subsystem} approval gate, run:\n"
                f"  hermes config set {subsystem}.write_approval {val}")
    try:
        if set_mode_fn(enabled) is False:  # the setter already said why
            return f"{subsystem}.write_approval was not changed."
    except Exception as e:
        return f"Failed to set {subsystem}.write_approval: {e}"
    return f"{subsystem}.write_approval set to '{'on' if enabled else 'off'}'."
