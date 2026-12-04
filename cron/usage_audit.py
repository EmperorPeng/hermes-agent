"""Append and expire recognized per-fire usage records in the active profile."""

import re

from hermes_cli.audit_retention import audit_file_lock, sweep_audit_files


def append_record(path, line):
    with audit_file_lock(path), path.open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")


def _fire_record(row):
    return (isinstance(row.get("job_id"), str) and bool(row["job_id"])
            and isinstance(row.get("fire_id"), str) and re.fullmatch("[a-f0-9]{32}", row["fire_id"]) is not None)


def prune_usage_audit():
    from hermes_constants import get_hermes_home
    path = get_hermes_home().resolve() / "cron" / "usage_audit.jsonl"
    sweep_audit_files(path, _fire_record, temp_prefix=".usage-audit-")
