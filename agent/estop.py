"""Global emergency stop (ESTOP) — a resumable pause for NEW work only.

``hermes pause`` writes a sentinel at ``$HERMES_HOME/ESTOP``; ``hermes resume``
removes it. While it exists the cron scheduler, kanban dispatcher and new gateway
turns skip work; in-flight work is never killed. The check is one or two uncached
``os.stat`` calls (process home + fleet root when they differ). The body is optional
JSON ``{"reason", "engaged_at"}``; a corrupt/empty file still counts as engaged
(fail safe, e.g. ``touch ~/.hermes/ESTOP``). Ported from gastownhall/gastown estop.go (MIT).
"""

from __future__ import annotations

import json
import logging
import threading
from contextlib import suppress
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Optional

from agent.i18n import t

SENTINEL_NAME = "ESTOP"

# Per-component "logged already for this engagement" flags: log once per engagement, not per tick.
_log_lock = threading.Lock()
_logged_components: set[str] = set()


def _hermes_home() -> Path:
    from hermes_constants import get_hermes_home
    return get_hermes_home()


def _canonical_root() -> Path:
    from hermes_constants import get_default_hermes_root
    return get_default_hermes_root()


def sentinel_path() -> Path:
    """Path of the ESTOP sentinel this process would write on `hermes pause`."""
    return _hermes_home() / SENTINEL_NAME


def _candidate_sentinel_paths() -> list:
    """Profile home first, then the fleet root if it is a different directory: a profile
    gateway (HERMES_HOME=~/.hermes/profiles/<n>) must still honor an operator's ~/.hermes/ESTOP."""
    primary = sentinel_path()
    root = _canonical_root() / SENTINEL_NAME
    try:
        distinct = root.resolve() != primary.resolve()
    except Exception:
        # Non-Path test doubles fail .resolve(); plain equality still dedupes.
        distinct = root != primary
    return [primary, root] if distinct else [primary]


def is_engaged() -> bool:
    """True if ANY candidate sentinel exists; fail SAFE (True) on stat errors."""
    saw_stat_error = False
    try:
        paths = _candidate_sentinel_paths()
    except Exception:
        return True  # An unknown fleet root cannot establish that the global stop is absent.
    for path in paths:
        try:
            path.stat()
            return True
        except FileNotFoundError:
            continue
        except OSError:
            saw_stat_error = True
    return saw_stat_error


def engage(reason: Optional[str] = None) -> Path:
    """Create the ESTOP sentinel. Idempotent; re-engaging updates the file."""
    path = sentinel_path()
    payload = {"engaged_at": datetime.now(UTC).isoformat(), "reason": reason or None}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except OSError:
        try:  # An empty/partial sentinel still pauses, if it can actually be created.
            path.touch(exist_ok=True)
        except OSError as exc:
            try:
                path.stat()
            except OSError:
                raise OSError("Could not create or verify the emergency-stop sentinel") from exc
    return path


def disengage() -> bool:
    """Remove every visible sentinel (process-local and fleet-root)."""
    lifted = False
    try:
        paths = _candidate_sentinel_paths()
    except Exception:
        return False  # Never partially resume when the fleet-wide state is unknown.
    for path in paths:
        try:
            path.unlink()
            lifted = True
        except (OSError, AttributeError):
            continue
    return lifted


def get_state() -> Optional[dict]:
    """Return ``{"reason", "engaged_at"}`` or None when not engaged; an unreadable/corrupt
    body still reports engaged with both fields None."""
    if not is_engaged():
        return None
    state = {"reason": None, "engaged_at": None}
    try:
        paths = _candidate_sentinel_paths()
    except Exception:
        return state
    for path in paths:
        try:
            path.stat()
        except FileNotFoundError:
            continue
        except OSError:
            return state
        except AttributeError:
            continue
        with suppress(OSError, ValueError, AttributeError):
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                state = {"reason": raw.get("reason") or None, "engaged_at": raw.get("engaged_at") or None}
                break
    # The first check already observed a sentinel or an error. If the second
    # lookup sees no file, it cannot tell a concurrent removal from an earlier
    # stat failure; conservatively report paused for this observation.
    return state


def paused_reply() -> Optional[str]:
    """Short user-facing notice for new gateway turns, or None if not paused."""
    state = get_state()
    if state is None:
        return None
    tag = f" ({state['reason']})" if state.get("reason") else ""
    return f"⏸️ Hermes is paused{tag}. New work is on hold; run `hermes resume` to pick things back up."


def pause_command(args: str) -> str:
    """``/pause [reason]`` / ``/pause off``: the reply every surface (messaging, CLI, TUI) shows. The
    sentinel is global, so the effect is the same wherever it is typed."""
    args = args.strip()
    if args.lower() in {"off", "resume", "stop", "disengage"}:
        lifted = disengage()
        if is_engaged():
            return "Unable to confirm resume: an emergency-stop sentinel remains or cannot be checked."
        return t("gateway.pause.resumed") if lifted else t("gateway.pause.not_paused")
    state = get_state()
    if state is not None and not args:
        suffix = t("gateway.pause.reason_suffix", reason=state.get("reason")) if state.get("reason") else ""
        return t("gateway.pause.already_paused", suffix=suffix)
    try:
        engage(reason=args or None)
    except OSError:
        return "Unable to confirm pause: the emergency-stop sentinel could not be created."
    suffix = t("gateway.pause.reason_suffix", reason=args) if args else ""
    return t("gateway.pause.paused", suffix=suffix)


def check_paused(component: str, logger: logging.Logger) -> bool:
    """Return True when engaged, logging once per engagement per component (re-armed after a resume)."""
    if not is_engaged():
        with _log_lock:
            _logged_components.discard(component)
        return False
    with _log_lock:
        first = component not in _logged_components
        _logged_components.add(component)
    if first:
        reason = (get_state() or {}).get("reason")
        suffix = f" (reason: {reason})" if reason else ""
        logger.info(
            "%s dispatch paused by global emergency stop%s — remove with `hermes resume` (%s)",
            component, suffix, sentinel_path(),
        )
    return True
