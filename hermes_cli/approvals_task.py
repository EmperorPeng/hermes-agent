"""Display exact approvals attributed to a runtime task or Kanban worker card."""

import json
import sqlite3
import sys

from approval.task_status import task_approvals
from hermes_constants import get_default_hermes_root, get_hermes_home


def task_command(args):
    try:
        root = get_default_hermes_root().resolve()
        board = None
        if args.board is not None:
            from hermes_cli.kanban_operator_review import fleet_board_path

            board = fleet_board_path(root, args.board)
        result = task_approvals(root, get_hermes_home().resolve(), args.task_id,
                                board=board, before=args.before, limit=args.limit)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"Could not read task approvals: {exc}", file=sys.stderr)
        return 1
    if args.board is not None:
        result["board"] = args.board
    if args.json:
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0
    if not result["approvals"]:
        print("No indexed tool approvals for this task in the current profile.")
    for entry in result["approvals"]:
        print(f"{entry['tool']} ({entry['lane']})  {entry['status']}  approval={entry['approval_id']}")
        if entry["proposal_id"]:
            print(f"  proposal={entry['proposal_id']}")
        if entry["receipt_id"]:
            role = entry.get("dispatch_role", "dispatch")
            print(f"  {role}={entry['dispatch_state']}  receipt={entry['receipt_id']}")
        if entry["reviewed_effect"]:
            print(f"  operator outcome={entry['reviewed_effect']}")
    if result["next_before"] is not None:
        print(f"More approvals available with --before {result['next_before']}.")
    return 0
