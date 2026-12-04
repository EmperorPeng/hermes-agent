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
            choices = {str(number): entry for number, entry in enumerate(entries, start=1)}
            for number, entry in choices.items():
                # repr escapes terminal controls and keeps ordinary Unicode legible.
                print(f"{number:>3}. {entry!r}")
            words = input("add, edit NUMBER, delete NUMBER [NUMBER ...], refresh, or quit> ").strip().split()
            if not words or words == ["quit"]:
                return
            if words == ["refresh"]:
                continue
            action, numbers = words[0], words[1:]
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
                print("Type add, or select displayed entry numbers for edit or delete.")
                continue
            if result["success"]:
                print(result["message"])
            else:
                print(f"Change refused: {result['error']!r}", file=sys.stderr)
    except (EOFError, KeyboardInterrupt):
        print()
    except (OSError, RuntimeError) as exc:
        raise SystemExit(f"Cannot manage built-in memory: {exc}") from exc
