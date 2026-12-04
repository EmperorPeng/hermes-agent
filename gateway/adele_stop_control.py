"""Authenticated Adele commands on the local gateway control socket."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
from dataclasses import asdict
from pathlib import Path

from hermes_constants import get_default_hermes_root
from persistence.authority.adele_stop import (
    StopControlConflict,
    StopStateUnavailable,
    read_gateway_observations,
    read_stop_state,
    record_emergency_stop,
    record_rearm,
)

STATUS_VERB = "adele-stop-status"
STOP_VERB = "adele-emergency-stop"
REARM_VERB = "adele-rearm"
_TRUST_DIRECTORY = Path("/etc/adele")
_TRUST_FILENAME = "fleet-operators.json"
_MAX_TRUST_BYTES = 64 * 1024
_FIELDS = {
    STOP_VERB: {"request_id", "reason"},
    REARM_VERB: {"request_id", "authority_epoch", "generation", "review_id"},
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


def _authorize(root: Path, verb: str, params: dict) -> tuple[str, dict]:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    envelope_fields = {"fleet_id", "key_id", "signature"}
    if set(params) != _FIELDS[verb] | envelope_fields:
        raise ValueError("Invalid Adele control request fields")
    for field, value in params.items():
        if field == "generation":
            if type(value) is not int or not 1 <= value <= 2**63 - 2:
                raise ValueError("Invalid Adele stop generation")
        elif not isinstance(value, str) or len(value) > (1024 if field == "reason" else 256):
            raise ValueError("Invalid Adele control request value")
        elif field != "reason" and not value.strip():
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

    return "ed25519:" + hashlib.sha256(key).hexdigest(), {
        field: params[field] for field in _FIELDS[verb]
    }


def register_control_verbs(server, home: Path) -> None:
    """Expose Adele only through the peer-authenticated control dispatcher."""
    if os.name != "posix":
        return

    def fleet_root() -> Path:
        return get_default_hermes_root(home=home).resolve()

    def status(params, _peer):
        if params:
            raise ValueError("Adele stop status takes no parameters")
        try:
            root = fleet_root()
            state = read_stop_state(root)
        except (OSError, StopStateUnavailable):
            return {"state": "unavailable"}
        try:
            observations = read_gateway_observations(root, state) if state and state.latched else []
        except StopStateUnavailable:
            observations = None
        return {"state": "available", "stop": asdict(state) if state else None,
                "gateway_observations": observations}

    def mutate(verb, params):
        root = fleet_root()
        subject, request = _authorize(root, verb, params)
        write = record_emergency_stop if verb == STOP_VERB else record_rearm
        try:
            state, replayed = write(root, subject=subject, **request)
        except StopControlConflict as exc:
            return {"status": "rejected", "request_id": request["request_id"], "reason": str(exc)}
        except StopStateUnavailable:
            return {"status": "unconfirmed", "request_id": request["request_id"]}
        # This receipt proves the local transaction. Executor confirmation and
        # external-effect reconciliation are reported separately.
        return {"status": "accepted", "request_id": request["request_id"],
                "replayed": replayed, "stop": asdict(state)}

    server.private_handlers.update({
        STATUS_VERB: status,
        STOP_VERB: lambda params, _peer: mutate(STOP_VERB, params),
        REARM_VERB: lambda params, _peer: mutate(REARM_VERB, params),
    })
