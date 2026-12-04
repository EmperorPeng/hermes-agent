"""``hermes memory`` subcommand parser."""

from __future__ import annotations

from typing import Callable
from pathlib import Path

from hermes_cli.subcommands._shared import add_yes_flag


def build_memory_parser(subparsers, *, cmd_memory: Callable) -> None:
    """Attach the ``memory`` subcommand to ``subparsers``."""
    memory_parser = subparsers.add_parser(
        "memory", help="Manage built-in memory and configure external providers",
        description="Review built-in memory entries or configure external memory providers.\n\n"
            "Catalog providers (e.g. honcho, hindsight, supermemory,\n"
            "mem0, openviking, holographic): hermes plugins install <name>.\n\n"
            "Only one external provider can be active at a time.\n"
            "Built-in memory (MEMORY.md/USER.md) is always active.")
    memory_sub = memory_parser.add_subparsers(dest="memory_command")
    _setup_parser = memory_sub.add_parser(
        "setup", help="Interactive provider selection and configuration")
    _setup_parser.add_argument(
        "provider", nargs="?", default=None,
        help="Provider to configure directly (e.g. honcho), skipping the picker")
    memory_sub.add_parser("status", help="Show current memory provider config")
    retention = memory_sub.add_parser("retention-status", help="Show content-free memory and restore evidence counts")
    retention.add_argument("--json", action="store_true", help="Emit machine-readable counts and restore scope")
    retention.add_argument("--compare-ledger", type=Path, metavar="ENCRYPTED_LEDGER",
                           help="Compare a standalone encrypted deletion ledger with this profile")
    retention.add_argument("--identity", type=Path, help="age identity for --compare-ledger")
    prune = memory_sub.add_parser("prune", help="Remove built-in memory entries at their fifth anniversary")
    prune.add_argument("--target", choices=["all", "memory", "user"], default="all")
    prune.add_argument("--dry-run", action="store_true", help="Count eligible entries without changing files")
    memory_sub.add_parser("off", help="Disable external provider (built-in only)")
    manage = memory_sub.add_parser("manage", help="Add, review, edit or delete individual built-in memory entries")
    manage.add_argument("--target", choices=["memory", "user"], default="memory",
                        help="Review agent notes (memory) or the user profile (user)")
    _reset_parser = memory_sub.add_parser(
        "reset", help="Erase all built-in memory (MEMORY.md and USER.md)")
    add_yes_flag(_reset_parser)
    _reset_parser.add_argument(
        "--target", choices=["all", "memory", "user"], default="all",
        help="Which store to reset: 'all' (default), 'memory', or 'user'")
    memory_parser.set_defaults(func=cmd_memory)
