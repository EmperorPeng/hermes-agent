"""Direct local review of a selected profile's built-in memory."""

import sys

from hermes_cli.config_backend import require_file_tooling


def _replacement():
    print("Enter the new text. Finish with a line containing only a period. An empty edit cancels.")
    lines = []
    while True:
        line = input()
        if line == ".":
            return "\n".join(lines).strip()
        # Dot-stuff a line beginning with a period to enter it literally.
        lines.append(line[1:] if line.startswith("..") else line)


def manage_entries(target: str) -> None:
    from hermes_cli.main import _require_tty
    from hermes_constants import display_hermes_home
    from tools.memory_tool import configured_memory_store

    _require_tty("memory manage")
    require_file_tooling("hermes memory manage")
    store = configured_memory_store()
    print(f"Built-in {target} entries in {display_hermes_home()}")
    try:
        while True:
            snapshot = store.entries_for_review(target)
            if not snapshot["success"]:
                raise SystemExit(snapshot["error"])
            entries = snapshot["entries"]
            if not entries:
                print("No entries.")
                return
            choices = {str(number): entry for number, entry in enumerate(entries, start=1)}
            for number, entry in choices.items():
                # repr escapes terminal controls and keeps ordinary Unicode legible.
                print(f"{number:>3}. {entry!r}")
            words = input("edit NUMBER, delete NUMBER, refresh, or quit> ").strip().split()
            if not words or words == ["quit"]:
                return
            if words == ["refresh"]:
                continue
            if len(words) != 2 or words[0] not in {"edit", "delete"} or words[1] not in choices:
                print("Choose a displayed entry number.")
                continue
            entry = choices[words[1]]
            replacement = None
            if words[0] == "edit":
                replacement = _replacement()
                if not replacement:
                    continue
            result = store.change_reviewed_entry(target, entry, replacement)
            if result["success"]:
                print("Entry updated." if replacement is not None else "Entry deleted.")
            else:
                print(f"Change refused: {result['error']!r}", file=sys.stderr)
    except (EOFError, KeyboardInterrupt):
        print()
    except (OSError, RuntimeError) as exc:
        raise SystemExit(f"Cannot manage built-in memory: {exc}") from exc
