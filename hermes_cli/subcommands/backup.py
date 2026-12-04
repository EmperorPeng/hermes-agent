"""``hermes backup`` subcommand parser."""

from __future__ import annotations

from argparse import ArgumentTypeError
from typing import Callable


def _non_negative_keep(value: str) -> int:
    # A negative keep would slice away the NEWEST archives instead of the oldest.
    if not value.isdecimal():
        raise ArgumentTypeError("must be a non-negative integer (0 keeps everything)")
    return int(value)


def build_backup_parser(subparsers, *, cmd_backup: Callable) -> None:
    """Attach the ``backup`` subcommand to ``subparsers``."""
    backup_parser = subparsers.add_parser(
        "backup", help="Back up Hermes home directory to a zip file",
        description="Create a zip archive of your entire Hermes configuration, "
        "skills, sessions, and data (excludes the hermes-agent codebase). "
        "Use --quick for a fast snapshot of just critical state files.")
    destinations = backup_parser.add_mutually_exclusive_group()
    destinations.add_argument(
        "-o",
        "--output", help="Output path for the zip file (default: ~/hermes-backup-<timestamp>.zip)")
    destinations.add_argument("--personal-onedrive", action="store_true",
        help="Write an encrypted selection to the registered Windows personal OneDrive sync folder")
    modes = backup_parser.add_mutually_exclusive_group()
    modes.add_argument(
        "-q", "--quick", action="store_true",
        help="Quick snapshot: only critical state files (config, state.db, .env, auth, cron)")
    from hermes_cli.backup_selection import SECTIONS
    modes.add_argument("--include", action="append", choices=sorted(SECTIONS),
        help="Back up this data group in the active profile. Repeat to combine groups.")
    backup_parser.add_argument("--recipient", metavar="AGE_PUBLIC_KEY",
        help="With --include, encrypt the ZIP to this native age recipient (requires the age CLI)")
    backup_parser.add_argument(
        "-l", "--label", help="Label for the snapshot (only used with --quick)")
    backup_parser.add_argument(
        "-k", "--keep", type=_non_negative_keep, metavar="N",
        help="After a full backup, delete older hermes-backup-*.zip files in the output "
             "directory beyond the newest N (local default 3; personal OneDrive retains every backup)")
    backup_parser.set_defaults(func=cmd_backup)
