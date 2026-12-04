"""Direct local review of a selected profile's built-in memory."""

import sys

from hermes_cli.config_backend import require_file_tooling


def _entry_text():
    print("Enter the entry text. Finish with a line containing only a period. Empty input cancels.")
    lines = []
    while True:
        line = input()
        if line == ".":
            return "\n".join(lines).strip()
        # Dot-stuff a line beginning with a period to enter it literally.
        lines.append(line[1:] if line.startswith("..") else line)


def _source_calls(home, events):
    """Check bound result IDs only. Never read the original tool or conversation text."""
    from contextlib import closing
    import sqlite3
    from hermes_cli.sqlite_safe_read import connect_tracked
    from persistence.sqlite._state.holders import read_only_db_uri
    from tools.memory_history import call_hash

    wanted = {}
    for event in events:
        if "session" in event and "call_hash" in event:
            wanted.setdefault(event["session"], set()).add(event["call_hash"])
    if not wanted:
        return {}
    path = home / "state.db"
    try:
        if not path.is_file():
            return {session: set() for session in wanted}
        with closing(connect_tracked(read_only_db_uri(path), uri=True, tracking_path=path)) as conn:
            conn.execute("BEGIN")
            found = {}
            for session, references in wanted.items():
                rows = conn.execute("SELECT tool_call_id FROM messages WHERE session_id=? AND role='tool' "
                                    "AND tool_call_id IS NOT NULL", (session,))
                indexed = (call_hash(session, row[0]) for row in rows if isinstance(row[0], str))
                found[session] = references.intersection(indexed)
            return found
    except (OSError, sqlite3.Error):
        return {}


def _show_history(home, events):
    if events is None:
        print("The selected entry changed. Choose it again from the refreshed list.")
        return
    if not events or events[0]["action"] != "add":
        print("The original formation evidence is unknown.")
    indexed = _source_calls(home, events)
    labels = {"operator": "local operator", "tool": "memory tool", "store": "built-in store",
              "background_review": "background review", "approved_proposal": "approved memory proposal"}
    for event in events:
        print(f"{event['at']}  {event['action']}  {labels[event['source']]}")
        if event.get("proposed_by"):
            print(f"    Proposed by: {labels[event['proposed_by']]}")
        if evidence := event.get("formation"):
            print(f"    Observed in {evidence['conversations']} distinct conversations, "
                  f"{evidence['first_day']} to {evidence['last_day']} UTC.")
        for key in ("proposal", "receipt", "session"):
            if key in event:
                print(f"    {key}: {event[key]}")
        if "call_hash" in event and "session" in event:
            calls = indexed.get(event["session"])
            if calls is None:
                print("    Local conversation index unavailable.")
            elif event["call_hash"] in calls:
                print("    Matching tool result is indexed in this session.")
            else:
                print("    Matching tool result is absent from the current local session history.")


_POLICY_FIELDS = ("min_conversations", "min_days", "prior_age_fraction")


def _entry_policy(store, entry, args):
    from approval.preference_formation import entry_limits, formation_settings
    from hermes_cli.config import set_config_value, unset_config_value
    from hermes_cli.config_backend import CONFIG_MUTATION_LOCK
    from tools.memory_history import locked_entry_events
    from tools.memory_retention import _fingerprint

    if args and (len(args) != 2 or args[0] not in _POLICY_FIELDS):
        print("Use policy NUMBER, policy NUMBER SETTING VALUE, or policy NUMBER SETTING inherit.")
        print("Settings: " + ", ".join(_POLICY_FIELDS))
        return
    key = _fingerprint("user", entry)
    # The displayed number is never resolved against a newer list. Hold the
    # entry lock until the config write for its exact fingerprint is finished.
    with locked_entry_events(store._path_for("user"), "user", entry) as events, CONFIG_MUTATION_LOCK:
        if events is None:
            print("The selected entry changed. Choose it again from the refreshed list.")
            return
        settings = formation_settings()
        overrides = settings.get("per_entry", {})
        if not isinstance(overrides, dict) or not isinstance(overrides.get(key, {}), dict):
            raise ValueError("Check memory.preference_formation.per_entry in this profile's configuration.")
        if args:
            field, value = args
            path = f"memory.preference_formation.per_entry.{key}.{field}"
            if value == "inherit":
                if field in overrides.get(key, {}):
                    unset_config_value(path)
            else:
                parsed = float(value) if field == "prior_age_fraction" else int(value)
                updated = {**overrides.get(key, {}), field: parsed}
                entry_limits({**settings, "per_entry": {key: updated}}, key)
                set_config_value(path, str(parsed))
            settings = formation_settings()
            overrides = settings.get("per_entry", {})
        limits = entry_limits(settings, key)
        print(f"Policy key: {key}")
        for field, value in zip(_POLICY_FIELDS, limits):
            origin = "entry override" if field in overrides.get(key, {}) else "inherited"
            print(f"  {field} = {value} ({origin})")
        direct = next((event for event in reversed(events)
                       if event["source"] == "operator" and event["action"] == "edit"), None)
        if direct:
            print(f"Last recorded direct correction: {direct['at']}")
            if direct is not events[-1]:
                print(f"A later {events[-1]['source']} revision was recorded at {events[-1]['at']}.")
        else:
            print("No direct correction is recorded for this entry.")


def manage_entries(target: str) -> None:
    from hermes_cli.main import _require_tty
    from hermes_constants import display_hermes_home, get_hermes_home
    from tools.memory_tool import configured_memory_store

    _require_tty("memory manage")
    require_file_tooling("hermes memory manage")
    store = configured_memory_store()
    print(f"Built-in {target} entries in {display_hermes_home()}")
    policy_hint = ", policy NUMBER [SETTING VALUE]" if target == "user" else ""
    try:
        while True:
            snapshot = store.entries_for_review(target)
            if not snapshot["success"]:
                raise SystemExit(snapshot["error"])
            entries = snapshot["entries"]
            if not entries:
                print("No entries.")
            choices = {str(number): entry for number, entry in enumerate(entries, start=1)}
            for number, entry in choices.items():
                # repr escapes terminal controls and keeps ordinary Unicode legible.
                print(f"{number:>3}. {entry!r}")
            words = input(f"add, history NUMBER{policy_hint}, edit NUMBER, delete NUMBER [NUMBER ...], refresh, or quit> ").strip().split()
            if not words or words == ["quit"]:
                return
            if words == ["refresh"]:
                continue
            action, numbers = words[0], words[1:]
            if target == "user" and action == "policy" and numbers and numbers[0] in choices:
                try:
                    _entry_policy(store, choices[numbers[0]], numbers[1:])
                except ValueError as exc:
                    print(f"Cannot use that entry policy: {exc}", file=sys.stderr)
                except SystemExit as exc:
                    # The config CLI reports refused sets/unsets itself; return to the manager.
                    if exc.code != 1:
                        raise
                continue
            if action == "history" and len(numbers) == 1 and numbers[0] in choices:
                _show_history(get_hermes_home(), store.history_for_review(target, choices[numbers[0]]))
                continue
            if words == ["add"]:
                content = _entry_text()
                if not content:
                    continue
                result = store.add_reviewed_entry(target, content)
            elif action == "edit" and len(numbers) == 1 and numbers[0] in choices:
                content = _entry_text()
                if not content:
                    continue
                result = store.change_reviewed_entry(target, choices[numbers[0]], content)
            elif action == "delete" and numbers and all(number in choices for number in numbers):
                result = store.remove_reviewed_entries(target, [choices[number] for number in numbers])
            else:
                print("Type add, or select displayed entry numbers for history, edit or delete.")
                continue
            if result["success"]:
                print(result["message"])
            else:
                print(f"Change refused: {result['error']!r}", file=sys.stderr)
    except (EOFError, KeyboardInterrupt):
        print()
    except (OSError, RuntimeError) as exc:
        raise SystemExit(f"Cannot manage built-in memory: {exc}") from exc
