"""Report content-free counts from the selected profile's existing restore evidence."""

from contextlib import closing
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
import stat
from zipfile import BadZipFile

from hermes_cli import backup_deletion_ledger as portable
from hermes_cli.sqlite_safe_read import connect_tracked
from persistence.sqlite._state.holders import read_only_db_uri
from persistence.sqlite.admin._restore_retirement import read_restore_records
from tools import memory_age, memory_retention


_SCOPE = (
    "Local ZIP restore filters recorded permanent session deletions, matching pruned CLI session generations, "
    "and exact retired entries in their original built-in memory target.",
    "Existing archives retain their original bytes. Historical chats, paraphrases, external memory providers, "
    "direct file edits and deletions predating the evidence are outside exact-entry filtering.",
    "On a new device, use a current encrypted deletion ledger with the matching encrypted session-store selection. "
    "Include memory in that selection for portable file-memory recovery. A memory-only backup cannot bind the ledger.",
    "The v1 ledger carries permanent deletions, v2 adds CLI prune evidence and v3 can include file-memory evidence. "
    "Deliberately re-adding the same entry can make an older ledger obsolete.",
    "Encrypted memory selections can carry observed first-write dates tied to their archived file. "
    "Matching entries already at the destination retain their local age, including unknown age.",
)


def _signature(path):
    if path.resolve() != path:
        raise OSError("Cannot inspect redirected retention files")
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise OSError("Cannot inspect a non-regular retention file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _file_snapshot(home, filename, target):
    from tools.memory_tool_store import MemoryStore

    live = home / "memories" / filename
    ledger = memory_retention._ledger_path(home, target)
    paths = (live, ledger, memory_age.age_path(home, target))
    for _ in range(2):
        before = tuple(_signature(path) for path in paths)
        raw = live.read_text(encoding="utf-8-sig") if before[0] else ""
        entries = MemoryStore._parse_entries(raw)
        retired, pending = memory_retention._read(home, target, entries)
        dates = memory_age.known_dates(home, target, entries)
        today = datetime.now(UTC).date()
        entry_keys = (memory_retention._fingerprint(target, entry) for entry in entries)
        observed = [dates[key] for key in entry_keys if key in dates]
        if before == tuple(_signature(path) for path in paths):
            return {"state": "available", "file_present": before[0] is not None, "entries": len(entries),
                    "known_first_write": len(observed), "unknown_first_write": len(entries) - len(observed),
                    "due_now": sum(memory_age.due(day, today) for day in observed),
                    "retired": len(retired), "reconciled_in_flight_change": pending}, retired
    raise OSError("The file or its retention ledger changed during inspection")


def _session_snapshot(path):
    if _signature(path) is None:
        return {"state": "absent", "portable_store_id_available": False}, None, None
    with closing(connect_tracked(read_only_db_uri(path), uri=True, tracking_path=path)) as conn:
        conn.execute("BEGIN")
        records, pruned = read_restore_records(conn)
        # A permanent marker can be scoped to own routes or to shared routes as well.
        deleted = {(sid, bool(portable._record(json.loads(value)).get("own"))) for sid, value in records.items()}
        store_id = None
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_meta'").fetchone():
            try:
                store_id = portable._store_id(conn)
            except ValueError:
                pass  # Older stores can still have usable same-profile restore evidence.
    return ({"state": "available", "portable_store_id_available": store_id is not None,
             "permanent_session_deletions": len(deleted), "pruned_cli_generations": len(pruned)},
            store_id, {"permanent_sessions": deleted, "pruned_cli": pruned})


def _retention_policy(home):
    from hermes_cli.config_effective import load_user_config_effective
    from session_rules.activity import DEFAULT_SESSION_RETENTION_DAYS
    from yaml import YAMLError

    policy = {"conversation_design_years": 1, "long_term_memory_design_years": 5,
              "file_memory_age_expiry": "five_calendar_years_from_observed_first_write_utc",
              "file_memory_unknown_age": "retain"}
    try:
        sessions = load_user_config_effective(home / "config.yaml", fail_closed=True).get("sessions", {})
        if not isinstance(sessions, dict):
            raise ValueError
        enabled = sessions.get("auto_prune", False)
        days = sessions.get("retention_days", DEFAULT_SESSION_RETENTION_DAYS)
        if type(enabled) is not bool or type(days) is not int or days < 0:
            raise ValueError
        policy.update(state="available", session_auto_prune=enabled, ended_session_inactivity_days=days)
    except (OSError, ValueError, TypeError, RuntimeError, YAMLError):
        policy["state"] = "unavailable"
    return policy


def retention_status(home, *, archive=None, identity=None):
    home = Path(home).resolve()
    report = {"memory": {}, "session_store": {}, "portable_ledger": {"state": "not_inspected"},
              "retention_policy": _retention_policy(home), "restore_scope": list(_SCOPE)}
    evidence = {}
    for filename, target in memory_retention._FILES.items():
        try:
            report["memory"][target], evidence[target] = _file_snapshot(home, filename, target)
        except (OSError, UnicodeError, RuntimeError):
            report["memory"][target] = {"state": "unavailable"}
    try:
        report["session_store"], store_id, sessions = _session_snapshot(home / "state.db")
        if sessions is not None:
            evidence.update(sessions)
    except (OSError, ValueError, sqlite3.Error, RuntimeError):
        store_id = None
        report["session_store"] = {"state": "unavailable"}
    if archive is not None:
        try:
            ledger = portable.load_ledger(archive, identity)
            if store_id is None:
                report["portable_ledger"] = {"state": "local_store_identity_unavailable"}
            elif ledger.store_id != store_id:
                report["portable_ledger"] = {"state": "different_session_store"}
            else:
                records = {(sid, bool(json.loads(value).get("own"))) for sid, value in ledger.records.items()}
                exported = {"permanent_sessions": records, "pruned_cli": ledger.pruned,
                            **{target: set((ledger.file_memory or {}).get(target, [])) for target in ("memory", "user")}}
                counts = {key: ({"current_only": len(evidence[key] - values), "ledger_only": len(values - evidence[key])}
                                if key in evidence else {"state": "local_evidence_unavailable"})
                          for key, values in exported.items()}
                report["portable_ledger"] = {"state": "compared", "differences": counts}
        except (OSError, ValueError, KeyError, BadZipFile, RuntimeError):
            report["portable_ledger"] = {"state": "unavailable"}
    return report


def prune_command(args):
    from hermes_constants import get_hermes_home

    home = get_hermes_home().resolve()
    failed = False
    for filename, target in memory_retention._FILES.items():
        if args.target not in ("all", target):
            continue
        try:
            if args.dry_run:
                snapshot, _ = _file_snapshot(home, filename, target)
                print(f"{target}: {snapshot['due_now']} eligible entries")
            else:
                _, count = memory_age.prune_file(home / "memories" / filename, target)
                print(f"{target}: pruned {count} expired entries")
        except (OSError, UnicodeError, RuntimeError):
            print(f"{target}: retention operation could not be completed. Inspect retention-status.")
            failed = True
    if failed:
        raise SystemExit(1)


def status_command(args):
    from hermes_constants import get_hermes_home

    if bool(args.compare_ledger) != bool(args.identity):
        raise SystemExit("Supply --compare-ledger and --identity together.")
    report = retention_status(get_hermes_home(), archive=args.compare_ledger, identity=args.identity)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        policy = report["retention_policy"]
        print("Design targets: conversation history 1 year; long-term memory 5 years.")
        print("Built-in memory expires on the fifth anniversary of its recorded UTC first-write day. "
              "Entries with unknown dates are retained.")
        if policy["state"] == "available":
            print(f"Ended-session auto-prune: {'on' if policy['session_auto_prune'] else 'off'}; "
                  f"configured inactivity threshold {policy['ended_session_inactivity_days']} days.")
        else:
            print("Session prune settings are unavailable.")
        for target, value in report["memory"].items():
            print(f"{target}: " + (f"{value['entries']} current entries, {value['retired']} retired fingerprints, "
                                    f"{value['known_first_write']} dated, {value['unknown_first_write']} unknown age, "
                                    f"{value['due_now']} eligible for pruning"
                                     if value["state"] == "available" else value["state"]))
        store = report["session_store"]
        if store["state"] == "available":
            print(f"Session store: {store['permanent_session_deletions']} permanent deletions, "
                  f"{store['pruned_cli_generations']} pruned CLI generations")
            print("Portable store identity: " + ("available" if store["portable_store_id_available"] else "unavailable"))
        else:
            print("Session store: " + store["state"])
        ledger = report["portable_ledger"]
        print("Portable ledger: " + ledger["state"])
        for kind, difference in ledger.get("differences", {}).items():
            if "state" in difference:
                print(f"  {kind}: local evidence unavailable")
            else:
                print(f"  {kind}: {difference['current_only']} only in current evidence, "
                      f"{difference['ledger_only']} only in the supplied ledger")
        for line in report["restore_scope"]:
            print(line)
    incomplete = (report["retention_policy"]["state"] == "unavailable" or report["session_store"]["state"] == "unavailable"
                  or any(item["state"] == "unavailable" for item in report["memory"].values())
                  or (args.compare_ledger and report["portable_ledger"]["state"] != "compared"))
    if incomplete:
        raise SystemExit(1)
