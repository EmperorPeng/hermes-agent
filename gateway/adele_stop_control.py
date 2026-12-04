"""Authenticated Adele commands on the local gateway control socket."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import stat
import time
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

from hermes_constants import get_default_hermes_root
from persistence.authority.adele_codex_usage import (
    CodexUsageBusy, CodexUsageConflict, CodexUsageUnavailable, codex_usage_slot, read_codex_resolution, read_codex_usage_hold,
)
from persistence.authority.adele_stop import (
    StopControlConflict,
    StopStateUnavailable,
    gateway_observation_digest,
    gateway_work_observation,
    read_emergency_stop_receipt,
    read_stop_snapshot,
    record_emergency_stop,
    record_rearm,
    record_recovery_review,
)

STATUS_VERB = "adele-stop-status"
STOP_RECEIPT_VERB = "adele-stop-receipt"
TASK_STATUS_VERB = "adele-task-status"
TASK_RUNS_VERB = "adele-task-runs"
PRESENCE_VERB = "adele-personal-presence"
PRESENCE_WRITE_VERB = "adele-personal-presence-set"
WORK_DOCUMENT_VERB = "adele-work-document-prepare"
TASK_REVIEW_VERB = "adele-task-review"
RUN_STOP_INSPECT_VERB = "adele-kanban-run-stop-inspect"
RUN_CANCEL_VERB = "adele-kanban-run-cancel"
STOP_VERB = "adele-emergency-stop"
REARM_VERB = "adele-rearm"
REVIEW_VERB = "adele-recovery-review"
CODEX_RECONCILE_VERB = "adele-codex-usage-reconcile"
TOOL_RECONCILE_VERB = "adele-tool-dispatch-reconcile"
TOOL_EXIT_VERB = "adele-tool-exit-observe"
KANBAN_APPROVE_VERB = "adele-kanban-completion-approve"
_TRUST_DIRECTORY = Path("/etc/adele")
_TRUST_FILENAME = "fleet-operators.json"
_MAX_TRUST_BYTES = 64 * 1024
_FIELDS = {
    WORK_DOCUMENT_VERB: {"request_id", "profile", "board", "tenant", "task_id", "valid_until"},
    PRESENCE_WRITE_VERB: {"request_id", "profile", "board", "tenant", "mode", "mode_until", "issued_at", "valid_until", "revision"},
    STOP_VERB: {"request_id", "reason"},
    REARM_VERB: {"request_id", "authority_epoch", "generation", "review_id"},
    REVIEW_VERB: {"request_id", "authority_epoch", "generation", "evidence_ref", "observations_digest"},
    CODEX_RECONCILE_VERB: {"request_id", "hold_id", "evidence_ref"},
    TOOL_RECONCILE_VERB: {"request_id", "receipt_id", "outcome", "evidence_ref"},
    TOOL_EXIT_VERB: {"request_id", "receipt_id"},
    KANBAN_APPROVE_VERB: {"request_id", "task_id", "review_digest", "valid_until"},
    RUN_STOP_INSPECT_VERB: {"request_id", "board", "task_id", "run_id"},
    RUN_CANCEL_VERB: {"request_id", "board", "task_id", "run_id"},
}


def _trusted_policy(root: Path) -> dict:
    """Read operator keys from the system administrator's trust directory."""
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW") or os.geteuid() == 0:
        raise PermissionError("Adele operator control requires a non-root POSIX gateway")
    directory_fd = os.open(_TRUST_DIRECTORY, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        directory = os.fstat(directory_fd)
        if directory.st_uid != 0 or directory.st_mode & 0o022:
            raise PermissionError("Adele operator trust directory must be writable only by root")
        file_fd = os.open(_TRUST_FILENAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                          dir_fd=directory_fd)
        with os.fdopen(file_fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise PermissionError("Adele operator trust file must be a root-owned regular file")
            body = stream.read(_MAX_TRUST_BYTES + 1)
    finally:
        os.close(directory_fd)
    if len(body) > _MAX_TRUST_BYTES:
        raise PermissionError("Adele operator trust file exceeds its size limit")
    fleets = json.loads(body).get("fleets")
    if not isinstance(fleets, dict):
        raise PermissionError("Invalid Adele fleet trust configuration")
    fleet = fleets.get(str(root))
    if not isinstance(fleet, dict) or not isinstance(fleet.get("keys"), dict):
        raise PermissionError("Adele operators are not configured for this fleet")
    if not isinstance(fleet.get("fleet_id"), str) or not 0 < len(fleet["fleet_id"]) <= 256:
        raise PermissionError("Invalid Adele fleet identity")
    if any(isinstance(other, dict) and other.get("fleet_id") == fleet["fleet_id"]
           for home, other in fleets.items() if home != str(root)):
        raise PermissionError("Adele fleet identity must be unique")
    return fleet


def _decode(value: str, size: int) -> bytes:
    if not isinstance(value, str) or len(value) != 4 * ((size + 2) // 3):
        raise ValueError("Invalid Adele operator key or signature encoding")
    decoded = base64.b64decode(value, validate=True)
    if len(decoded) != size:
        raise ValueError("Invalid Adele operator key or signature length")
    return decoded


def _subject(key: bytes) -> str:
    return "ed25519:" + hashlib.sha256(key).hexdigest()


def _authorize(root: Path, verb: str, params: dict) -> tuple[str, dict, dict]:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    envelope_fields = {"fleet_id", "key_id", "signature"}
    fields = _FIELDS[verb]
    if verb == KANBAN_APPROVE_VERB and "board" in params:
        fields = fields | {"board"}
    if verb == TOOL_RECONCILE_VERB and "exit_observation_id" in params:
        fields = fields | {"exit_observation_id"}
    if set(params) != fields | envelope_fields:
        raise ValueError("Invalid Adele control request fields")
    for field, value in params.items():
        if field == "generation":
            if type(value) is not int or not 1 <= value <= 2**63 - 2:
                raise ValueError("Invalid Adele stop generation")
        elif not isinstance(value, str) or len(value) > (1024 if field == "reason" else 256):
            raise ValueError("Invalid Adele control request value")
        elif not value.strip() and field != "reason" and not (verb in (PRESENCE_WRITE_VERB, WORK_DOCUMENT_VERB) and field == "tenant"):
            raise ValueError("Missing Adele control request value")

    try:
        policy = _trusted_policy(root)
        entry = policy["keys"].get(params["key_id"])
        if not isinstance(entry, dict) or entry.get(verb) is not True:
            raise PermissionError("Adele operator is not authorized for this command")
        if params["fleet_id"] != policy["fleet_id"]:
            raise PermissionError("Adele request targets a different fleet")
        key = _decode(entry.get("public_key"), 32)
        signature = _decode(params["signature"], 64)
        unsigned = {field: value for field, value in params.items() if field != "signature"}
        signed = json.dumps(
            {"protocol": "adele-stop-v1", "verb": verb, "params": unsigned},
            ensure_ascii=True, separators=(",", ":"), sort_keys=True,
        ).encode("ascii")
        Ed25519PublicKey.from_public_bytes(key).verify(signature, signed)
    except (OSError, ValueError, TypeError, AttributeError, InvalidSignature) as exc:
        raise PermissionError("Adele operator authorization failed") from exc

    return _subject(key), {
        field: params[field] for field in fields
    }, policy


def _required_gateways(policy: dict) -> frozenset[str]:
    homes = policy.get("recovery_gateways")
    if (not isinstance(homes, list) or not 0 < len(homes) <= 128
            or any(not isinstance(home, str) or not Path(home).is_absolute() for home in homes)
            or len(set(homes)) != len(homes)):
        raise PermissionError("Adele recovery requires an explicit roster of Gateway homes")
    return frozenset(homes)


def _trusted_reviewers(policy: dict) -> frozenset[str]:
    return frozenset(_subject(_decode(entry.get("public_key"), 32)) for entry in policy["keys"].values()
                     if isinstance(entry, dict) and entry.get(REVIEW_VERB) is True)


def register_control_verbs(server, home: Path) -> None:
    """Expose Adele only through the peer-authenticated control dispatcher."""
    if os.name != "posix":
        return

    def fleet_root() -> Path:
        return get_default_hermes_root(home=home).resolve()

    def status(params, _peer):
        from hermes_cli.adele_control import valid_status_request_id

        if params and (set(params) - {"fleet_id", "request_id"} or "fleet_id" not in params):
            raise ValueError("Adele stop status requires a fleet identity with an optional request ID")
        if "request_id" in params and not valid_status_request_id(params["request_id"]):
            raise ValueError("Invalid Adele status request ID")
        identity = {}
        required_homes = frozenset()
        try:
            root = fleet_root()
            if params:
                policy = _trusted_policy(root)
                if params["fleet_id"] != policy["fleet_id"]:
                    return {"state": "unavailable", "code": "target_unverified"}
                identity = {"fleet_id": policy["fleet_id"]}
                if "request_id" in params:
                    identity["request_id"] = params["request_id"]
                try:
                    required_homes = _required_gateways(policy)
                except PermissionError:
                    pass  # Latch status remains available without a configured recovery roster.
            state, observations = read_stop_snapshot(root)
        except (OSError, ValueError, TypeError, AttributeError, StopStateUnavailable):
            return {"state": "unavailable", "code": "stop_state_unavailable", **identity}
        from approval.connector_effects import read_pending_connector_removals
        from approval.dispatch_journal import read_pending_tool_dispatches

        return {"state": "available", **identity, "stop": asdict(state) if state else None,
                "codex_usage": read_codex_usage_hold(root),
                "tool_dispatches": read_pending_tool_dispatches(root),
                "connector_removals": read_pending_connector_removals(root),
                "gateway_observations": observations,
                "gateway_work": asdict(gateway_work_observation(state, observations, required_homes)),
                "observations_digest": gateway_observation_digest(observations) if observations else None}

    def presence(params, _peer):
        from hermes_cli.adele_control import valid_board, valid_status_request_id
        from hermes_cli.kanban_attention import presence_snapshot
        from hermes_cli.kanban_commitments import _owner
        from hermes_cli.kanban_operator_review import fleet_board_path

        if (set(params) != {"fleet_id", "request_id", "profile"} or not valid_status_request_id(params["request_id"])
                or not isinstance(params["profile"], str) or not params["profile"].isprintable()
                or not 0 < len(params["profile"]) <= 256):
            raise ValueError("Invalid personal presence query")
        root = fleet_root()
        policy = _trusted_policy(root)
        if params["fleet_id"] != policy["fleet_id"]:
            return {"state": "unavailable", "code": "target_unverified"}
        unavailable = {"state": "unavailable", "code": "presence_unavailable", **params}
        scope = policy.get("personal_presence")
        if (not isinstance(scope, dict) or scope.get("gateway_home") != str(home.resolve())
                or scope.get("profile") != params["profile"] or params["profile"] != _owner()
                or not valid_board(scope.get("board")) or not isinstance(scope.get("tenant"), str)
                or len(scope["tenant"]) > 256 or (scope["tenant"] and not scope["tenant"].isprintable())):
            return unavailable
        try:
            path = fleet_board_path(root, scope["board"])
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN")
                observed = presence_snapshot(conn, (params["profile"], scope["tenant"]), int(time.time()))
                from hermes_cli import kanban_presence_control as correction
                target = {**params, "board": scope["board"], "tenant": scope["tenant"]}
                enabled = any(isinstance(key, dict) and key.get(PRESENCE_WRITE_VERB) is True and
                              correction.permitted(policy, home, {**target, "key_id": name}) for name, key in policy["keys"].items())
                revision = correction.revision(conn, params["profile"], scope["tenant"]) if enabled else None
        except (OSError, ValueError, RuntimeError, TypeError, sqlite3.Error):
            return unavailable
        return {"state": "available", **target, "presence": observed, "correction_revision": revision}

    def stop_receipt(params, _peer):
        from hermes_cli.adele_control import valid_receipt_query

        if not valid_receipt_query(params):
            raise ValueError("Invalid emergency stop receipt query")
        root = fleet_root()
        policy = _trusted_policy(root)
        if params["fleet_id"] != policy["fleet_id"]:
            return {"state": "unavailable", "code": "target_unverified"}
        entry = policy["keys"].get(params["key_id"])
        if not isinstance(entry, dict) or entry.get(STOP_VERB) is not True:
            return {"state": "unavailable", "code": "review_key_unavailable", **params}
        subject = _subject(_decode(entry.get("public_key"), 32))
        try:
            receipt = read_emergency_stop_receipt(root, subject, params["stop_request_id"], params["reason_sha256"])
        except StopControlConflict:
            return {"state": "unavailable", "code": "stop_receipt_mismatch", **params}
        except StopStateUnavailable:
            return {"state": "unavailable", "code": "stop_receipt_unavailable", **params}
        if receipt is None:
            return {"state": "unavailable", "code": "stop_not_observed", **params}
        return {"state": "available", "recorded_stop": asdict(receipt), **params}

    def task_query(params, *, review=False, history=False):
        from hermes_cli.adele_control import valid_history_cursor, valid_status_request_id, valid_task_target
        from hermes_cli.kanban_operator_review import read_completion_proposal, read_run_history, read_task_status

        required = {"fleet_id", "board", "task_id"}
        if review:
            required.add("key_id")
        if history:
            required.add("cursor")
        if (set(params) - {"request_id"} != required or not valid_task_target(params["board"], params["task_id"])
                or ("request_id" in params and not valid_status_request_id(params["request_id"]))
                or (history and not valid_history_cursor(params["cursor"]))):
            raise ValueError("Invalid Adele task status query")
        root = fleet_root()
        policy = _trusted_policy(root)
        if params["fleet_id"] != policy["fleet_id"]:
            return {"state": "unavailable", "code": "target_unverified"}
        identity = dict(params)
        try:
            if history:
                page = read_run_history(root, policy["fleet_id"], params["board"], params["task_id"], params["cursor"])
                return {"state": "available", "history": page, **identity}
            if review:
                key_id = params["key_id"]
                key = policy["keys"].get(key_id) if isinstance(key_id, str) else None
                if not isinstance(key, dict) or key.get(KANBAN_APPROVE_VERB) is not True:
                    return {"state": "unavailable", "code": "review_key_unavailable", **identity}
                draft = read_completion_proposal(root, policy["fleet_id"], params["board"], params["task_id"], key_id)
                return {"state": "available", "proposal": draft, **identity}
            task = read_task_status(root, policy["fleet_id"], params["board"], params["task_id"])
            if task:
                from hermes_cli.kanban_desktop_card_scope import available_profile
                for scope in ("meeting_candidates", "card_approval_history"):
                    if policy.get(scope):
                        profile = available_profile(root, home, policy[scope], params["board"], params["task_id"])
                        if profile is not None:
                            task[f"desktop_{scope}_profile"] = profile
            if task and policy.get("document_passage_search"):
                from hermes_cli.kanban_desktop_project_records import available_profile as records_profile
                profile = records_profile(root, home, policy, params["board"], params["task_id"])
                if profile is not None:
                    task["desktop_project_records_profile"] = profile
            if task and task.get("completion_receipt"):
                from hermes_cli.kanban_desktop_document import available_profile
                profile = available_profile(root, home, policy, params["board"], params["task_id"], task["completion_receipt"]["event_id"])
                if profile is not None:
                    task["desktop_document_profile"] = profile
        except (ValueError, OSError, RuntimeError, sqlite3.Error):
            return {"state": "unavailable", "code": "task_status_unavailable", **identity}
        return {"state": "available", "task": task, **identity}

    def work_brief(params, _peer, *, measurements=False):
        from hermes_cli.adele_control import valid_status_request_id
        from hermes_cli import kanban_desktop_work_brief as work
        selector = "days" if measurements else "after"
        if set(params) != {"profile", selector, "fleet_id", "request_id"} or not valid_status_request_id(params["request_id"]):
            raise ValueError("Invalid personal briefing request")
        root = fleet_root()
        policy = _trusted_policy(root)
        if params["fleet_id"] != policy["fleet_id"]:
            return {"state": "unavailable", "code": "target_unverified"}
        try:
            reader = work.measurements if measurements else work.listing
            page = reader(root, home, policy, params["profile"], params[selector])
            return {"state": "available", **params, **page}
        except (ValueError, TypeError, KeyError, AttributeError, OSError, RuntimeError, sqlite3.Error):
            return {"state": "unavailable", "code": "work_brief_unavailable", **params}

    def project_passages(params, _peer):
        from hermes_cli.kanban_desktop_passages import read, valid
        if not valid(params):
            raise ValueError("Invalid project search")
        root = fleet_root()
        policy = _trusted_policy(root)
        if params["fleet_id"] != policy["fleet_id"]:
            return {"state": "unavailable", "code": "target_unverified"}
        try:
            return read(root, home, policy, params)
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error):
            return {"state": "unavailable", "fleet_id": policy["fleet_id"], "request_id": params["request_id"]}

    def card_project_records(params, _peer):
        from hermes_cli.adele_control import valid_history_cursor, valid_status_request_id, valid_task_target
        from hermes_cli.kanban_desktop_project_records import read
        if (set(params) != {"fleet_id", "profile", "board", "task_id", "mode", "cursor", "request_id"} or
                not valid_task_target(params["board"], params["task_id"]) or not valid_status_request_id(params["request_id"])
                or not valid_history_cursor(params["cursor"]) or params["mode"] not in ("current", "history", "pr-evidence")):
            raise ValueError("Invalid card project record request")
        root = fleet_root()
        policy = _trusted_policy(root)
        if params["fleet_id"] != policy["fleet_id"]:
            return {"state": "unavailable", "code": "target_unverified"}
        try:
            return {"state": "available", **params, **read(root, home, policy, params)}
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error):
            return {"state": "unavailable", "fleet_id": policy["fleet_id"], "request_id": params["request_id"]}

    def meeting_candidates(params, _peer):
        from hermes_cli.adele_control import valid_status_request_id, valid_task_target
        from hermes_cli.kanban_desktop_meeting_times import read
        if (set(params) != {"fleet_id", "request_id", "profile", "board", "task_id"} or not valid_status_request_id(params["request_id"])
                or not valid_task_target(params["board"], params["task_id"])):
            raise ValueError("Invalid meeting candidate query")
        root = fleet_root()
        policy = _trusted_policy(root)
        if params["fleet_id"] != policy["fleet_id"]:
            return {"state": "unavailable", "code": "target_unverified"}
        try:
            return {"state": "available", **params, **read(root, home, policy, params)}
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, sqlite3.Error):
            return {"state": "unavailable", "fleet_id": policy["fleet_id"], "request_id": params["request_id"]}

    def card_approval_history(params, _peer):
        from hermes_cli.adele_control import valid_history_cursor, valid_status_request_id, valid_task_target
        from hermes_cli.kanban_desktop_card_approvals import read
        if (set(params) != {"fleet_id", "request_id", "board", "task_id", "profile", "cursor"}
                or not valid_task_target(params["board"], params["task_id"]) or not valid_status_request_id(params["request_id"])
                or not valid_history_cursor(params["cursor"])):
            raise ValueError("Invalid card approval history request")
        root = fleet_root()
        policy = _trusted_policy(root)
        if params["fleet_id"] != policy["fleet_id"]:
            return {"state": "unavailable", "code": "target_unverified"}
        try:
            return {"state": "available", **params, **read(root, home, policy, params)}
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error):
            return {"state": "unavailable", "fleet_id": policy["fleet_id"], "request_id": params["request_id"]}

    def document_control(params, *, publish):
        from hermes_cli import kanban_desktop_document as document
        if not document.valid_request(params):
            return {"status": "rejected", "code": "invalid_signed_request"}
        root = fleet_root()
        identity = {"request_id": params["request_id"], "fleet_id": params["fleet_id"]}
        try:
            _, _, policy = _authorize(root, KANBAN_APPROVE_VERB, document.original(params))
        except PermissionError:
            return {"status": "rejected", "code": "operator_not_authorized", **identity}
        except ValueError:
            return {"status": "rejected", "code": "invalid_signed_request", **identity}
        try:
            result = document.operate(root, home, policy, params, publish=publish)
            return {"state": "available", **identity, **result}
        except document.DocumentScopeError:
            return {"status": "rejected", "code": "operator_not_authorized", **identity}
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error):
            return {"state": "unavailable", "code": "document_unconfirmed", **identity}

    def signed_control(verb, params, *, receipt_only=False):
        root = fleet_root()
        try:
            subject, request, policy = _authorize(root, verb, params)
        except PermissionError:
            return {"status": "rejected", "code": "operator_not_authorized",
                    "request_id": params["request_id"]}
        except ValueError:
            return {"status": "rejected", "code": "invalid_signed_request"}
        identity = {"fleet_id": policy["fleet_id"], "request_id": request["request_id"]}
        if verb == WORK_DOCUMENT_VERB:
            from hermes_cli import kanban_desktop_work_brief as work
            from hermes_cli.kanban_work_documents import WorkProposalChanged, WorkProposalExpired
            try:
                receipt = work.prepare(root, home, policy, params)
            except WorkProposalChanged:
                return {"status": "rejected", "code": "source_changed", **identity}
            except WorkProposalExpired:
                return {"status": "rejected", "code": "request_expired", **identity}
            except PermissionError:
                return {"status": "rejected", "code": "operator_not_authorized", **identity}
            except (ValueError, OSError, RuntimeError, sqlite3.Error):
                return {"status": "unconfirmed", "code": "work_brief_unavailable", **identity}
            return {"status": "accepted", **identity, **receipt}
        if verb == PRESENCE_WRITE_VERB:
            from hermes_cli import kanban_presence_control as correction
            if not correction.valid(params):
                return {"status": "rejected", "code": "invalid_signed_request", **identity}
            if not correction.permitted(policy, home, params):
                return {"status": "rejected", "code": "operator_not_authorized", **identity}
            try:
                receipt = correction.apply(root, params)
            except correction.PresenceConflict:
                return {"status": "rejected", "code": "control_conflict", **identity}
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                return {"status": "unconfirmed", "code": "presence_unavailable", **identity}
            return {"status": "accepted", **identity, **receipt}
        if verb in (RUN_STOP_INSPECT_VERB, RUN_CANCEL_VERB):
            from hermes_cli.adele_control import valid_cancel_target, valid_stop_inspection
            from hermes_cli import kanban_run_cancel
            from hermes_cli.kanban_operator_review import read_run_stop_observation

            if not valid_stop_inspection(params):
                return {"status": "rejected", "code": "invalid_signed_request", **identity}
            identity.update(board=request["board"], task_id=request["task_id"], run_id=request["run_id"], key_id=params["key_id"])
            if verb == RUN_CANCEL_VERB:
                if not valid_cancel_target(params):
                    return {"status": "rejected", "code": "invalid_signed_request", **identity}
                if not kanban_run_cancel.permitted(policy, params):
                    return {"status": "rejected", "code": "operator_not_authorized", **identity}
                try:
                    receipt, replayed = kanban_run_cancel.submit(root, params)
                except kanban_run_cancel.CancelConflict:
                    return {"status": "rejected", "code": "control_conflict", **identity}
                except (OSError, RuntimeError, ValueError, sqlite3.Error):
                    return {"status": "unconfirmed", "code": "task_receipt_unavailable", **identity}
                return {"status": "accepted", "cancellation": receipt, "replayed": replayed, **identity}
            targets = policy["keys"][params["key_id"]].get("kanban_stop_targets")
            cards = targets.get(request["board"]) if isinstance(targets, dict) else None
            if not isinstance(cards, list) or request["task_id"] not in cards:
                return {"status": "rejected", "code": "operator_not_authorized", **identity}
            try:
                observation = read_run_stop_observation(root, request["board"], request["task_id"], int(request["run_id"]), params)
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                return {"state": "unavailable", "code": "task_status_unavailable", **identity}
            return {"state": "available", "observation": observation, **identity}
        if verb == KANBAN_APPROVE_VERB:
            from hermes_cli.adele_control import valid_task_target
            from hermes_cli.kanban_operator_review import OperatorReviewRequired, submit_completion

            if not valid_task_target(request.get("board"), request["task_id"]):
                return {"status": "rejected", "code": "invalid_signed_request", **identity}
            identity.update(board=request["board"], task_id=request["task_id"])
            try:
                receipt = submit_completion(root, params)
            except OperatorReviewRequired:
                return {"status": "rejected", "code": "control_conflict", **identity}
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                return {"status": "unconfirmed", "code": "task_receipt_unavailable", **identity}
            return {"status": "accepted", "completion_receipt": receipt, **identity}
        if verb in (TOOL_EXIT_VERB, TOOL_RECONCILE_VERB):
            from approval.dispatch_journal import DispatchRefusal, observe_dispatch_exit, reconcile_tool_dispatch
            try:
                if verb == TOOL_EXIT_VERB:
                    observation = observe_dispatch_exit(root, subject=subject, **request)
                    return {"status": "accepted", "receipt_id": request["receipt_id"],
                            "exit_observation_id": observation, **identity}
                replayed = reconcile_tool_dispatch(root, subject=subject, signed_request=params, **request)
            except DispatchRefusal:
                return {"status": "rejected", "code": "control_conflict", **identity}
            except ValueError:
                return {"status": "rejected", "code": "invalid_signed_request", **identity}
            except (OSError, sqlite3.Error):
                return {"status": "unconfirmed", "code": "tool_journal_unavailable", **identity}
            result = {"status": "accepted", "replayed": replayed, "receipt_id": request["receipt_id"],
                      "outcome": request["outcome"], **identity}
            if "exit_observation_id" in request:
                result["exit_observation_id"] = request["exit_observation_id"]
            return result
        if verb == CODEX_RECONCILE_VERB:
            from hermes_cli.kanban_operator_review import review_digest
            from persistence.authority.adele_codex_receipts import read_receipt

            decision = review_digest(params)
            scope = review_digest([policy["fleet_id"], str(home.resolve()), subject])
            try:
                if receipt_only:
                    archived = read_codex_resolution(root, scope, decision)
                    if archived is None:
                        return {"state": "unavailable", "code": "codex_receipt_unavailable", **identity}
                    return {"state": "available", "resolution": "operator_reconciled",
                            "decision_sha256": decision, **archived, **identity}
                archived = read_receipt(root, scope, decision)
                if archived is not None:
                    return {"status": "accepted", "replayed": True, "hold_id": archived["hold_id"], **identity}
                with codex_usage_slot(root, create=False) as slot:
                    replayed = slot.reconcile(subject=subject, scope=scope, decision=decision, **request)
            except (FileNotFoundError, CodexUsageBusy, CodexUsageConflict):
                return {"status": "rejected", "code": "control_conflict", **identity}
            except (CodexUsageUnavailable, OSError, sqlite3.Error):
                return {"status": "unconfirmed", "code": "codex_usage_unavailable", **identity}
            return {"status": "accepted", "replayed": replayed, "hold_id": request["hold_id"], **identity}
        review_id = None
        try:
            if verb == STOP_VERB:
                state, replayed = record_emergency_stop(root, subject=subject, **request)
            elif verb == REVIEW_VERB:
                state, replayed, review_id = record_recovery_review(
                    root, subject=subject, required_homes=_required_gateways(policy), **request)
            else:
                state, replayed = record_rearm(
                    root, subject=subject, required_homes=_required_gateways(policy),
                    trusted_reviewers=_trusted_reviewers(policy), **request)
                review_id = request["review_id"]
        except StopControlConflict as exc:
            return {"status": "rejected", "code": "control_conflict", "reason": str(exc), **identity}
        except StopStateUnavailable:
            return {"status": "unconfirmed", "code": "stop_state_unavailable", **identity}
        # This receipt proves the local transaction. Executor confirmation and
        # external-effect reconciliation are reported separately.
        result = {"status": "accepted", **identity,
                  "replayed": replayed, "stop": asdict(state)}
        if review_id is not None:
            result["review_id"] = review_id
        return result

    server.private_handlers.update({
        "adele-card-approval-history": card_approval_history,
        "adele-card-meeting-candidates": meeting_candidates,
        "adele-card-project-records": card_project_records,
        "adele-work-measurements": lambda params, peer: work_brief(params, peer, measurements=True),
        "adele-document-passages": project_passages,
        "adele-work-document-brief": work_brief,
        WORK_DOCUMENT_VERB: lambda params, _peer: signed_control(WORK_DOCUMENT_VERB, params),
        "adele-document-inspect": lambda params, _peer: document_control(params, publish=False),
        "adele-document-publish": lambda params, _peer: document_control(params, publish=True),
        STATUS_VERB: status,
        STOP_RECEIPT_VERB: stop_receipt,
        TASK_STATUS_VERB: lambda params, _peer: task_query(params),
        TASK_RUNS_VERB: lambda params, _peer: task_query(params, history=True),
        PRESENCE_VERB: presence,
        PRESENCE_WRITE_VERB: lambda params, _peer: signed_control(PRESENCE_WRITE_VERB, params),
        TASK_REVIEW_VERB: lambda params, _peer: task_query(params, review=True),
        KANBAN_APPROVE_VERB: lambda params, _peer: signed_control(KANBAN_APPROVE_VERB, params),
        RUN_STOP_INSPECT_VERB: lambda params, _peer: signed_control(RUN_STOP_INSPECT_VERB, params),
        RUN_CANCEL_VERB: lambda params, _peer: signed_control(RUN_CANCEL_VERB, params),
        STOP_VERB: lambda params, _peer: signed_control(STOP_VERB, params),
        REVIEW_VERB: lambda params, _peer: signed_control(REVIEW_VERB, params),
        REARM_VERB: lambda params, _peer: signed_control(REARM_VERB, params),
        CODEX_RECONCILE_VERB: lambda params, _peer: signed_control(CODEX_RECONCILE_VERB, params),
        "adele-codex-usage-receipt": lambda params, _peer: signed_control(CODEX_RECONCILE_VERB, params, receipt_only=True),
        TOOL_RECONCILE_VERB: lambda params, _peer: signed_control(TOOL_RECONCILE_VERB, params),
        TOOL_EXIT_VERB: lambda params, _peer: signed_control(TOOL_EXIT_VERB, params),
    })
