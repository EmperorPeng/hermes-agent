"""Pin interactive SSH approval to an authenticated multiplexed connection."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shlex
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from terminal_backends.remote_common import run_capture

_RESERVED_ENV = frozenset({
    "BASH_ENV", "ENV", "CDPATH", "SHELL", "SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "LD_PRELOAD", "LD_LIBRARY_PATH",
    "LD_AUDIT",
})
_OBSERVE = r"""
set -euo pipefail
identity() {
    builtin printf '%s\n' "${SSH_CONNECTION:?}"
    command -p cat -- /proc/sys/kernel/random/boot_id
    command -p id -u
    command -p id -g
}
observe() (
    local dir="$1"
    shift
    case "$dir" in
        '~') dir="$HOME" ;;
        '~/'*) dir="$HOME/${dir:2}" ;;
    esac
    builtin unset CDPATH
    builtin cd -P -- "$dir"
    identity
    builtin printf '%s\n' "$PWD"
    command -p stat -Lc '%d:%i' -- .
    for snapshot do
        if [[ -f "$snapshot" ]]; then
            command -p sha256sum < "$snapshot"
        elif [[ ! -e "$snapshot" && ! -L "$snapshot" ]]; then
            builtin printf '%s\n' missing
        else
            return 1
        fi
    done
)
"""
_PROBE = _OBSERVE + 'observe "$@"'
_EXECUTE = _OBSERVE + r"""
expected="$1"
dir="$2"
script="$3"
shift 3
builtin cd -P -- "$dir"
actual="$(observe . "$@" | command -p sha256sum)"
if [[ "${actual%% *}" != "$expected" ]]; then
    builtin printf '%s\n' 'The reviewed SSH execution target changed.' >&2
    exit 126
fi
exec /bin/bash --noprofile --norc -p -c "$script"
"""
_CONTROL = _OBSERVE + r"""
actual="$(identity | command -p sha256sum)"
[[ "${actual%% *}" == "$1" ]]
builtin cd -P -- "$2"
exec /bin/bash --noprofile --norc -p -c "$3"
"""


class SSHReviewUnavailable(RuntimeError):
    """The SSH connection or execution target cannot be verified."""


def _digest(data) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=True).encode("ascii")).hexdigest()


def _runtime_version(values: dict[str, str], unset: tuple[str, ...]) -> str:
    if any(name in _RESERVED_ENV or name.startswith("DYLD_")
           or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) for name in values):
        raise SSHReviewUnavailable("SSH connection and shell startup variables cannot be forwarded in this review.")
    return _digest([values, unset])


def _client_env(values: dict[str, str]) -> dict[str, str]:
    env = dict(os.environ)
    env.update(values)
    env["SHELL"] = "/bin/sh"
    return env


def _query(argv: list[str], *, timeout: int, env: dict[str, str]) -> subprocess.CompletedProcess:
    try:
        return run_capture(argv, timeout=timeout, check=True, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SSHReviewUnavailable("The approved SSH connection or remote target is unavailable.") from exc


def _require_private_directory(path: Path) -> None:
    try:
        parent = path.lstat()
    except OSError as exc:
        raise SSHReviewUnavailable("The SSH control socket directory is unavailable.") from exc
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o077:
        raise SSHReviewUnavailable("SSH review requires a private control socket directory.")


def _socket_version(path: Path) -> tuple[int, int, int]:
    _require_private_directory(path.parent)
    try:
        node = path.lstat()
    except OSError as exc:
        raise SSHReviewUnavailable("The SSH control socket is unavailable.") from exc
    if not stat.S_ISSOCK(node.st_mode) or node.st_uid != os.getuid() or node.st_mode & 0o077:
        raise SSHReviewUnavailable("SSH review requires a private control socket.")
    return node.st_dev, node.st_ino, node.st_ctime_ns


@dataclass(frozen=True)
class SSHReviewRoute:
    executable: str
    socket: Path
    host: str
    user: str
    port: int
    version: tuple[int, int, int]
    master_pid: int

    def _argv(self, flags=()) -> list[str]:
        # The mux client normally falls back to a new network connection.
        # A fixed failing proxy turns that fallback into a closed failure.
        return [
            self.executable, "-F", "none", "-T", "-S", str(self.socket),
            "-o", "ControlMaster=no", "-o", "ProxyCommand=/bin/false",
            "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=5",
            "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
            "-p", str(self.port), *flags, "--", f"{self.user}@{self.host}",
        ]

    def _active_master(self) -> int:
        version = _socket_version(self.socket)
        if version != self.version:
            raise SSHReviewUnavailable("The reviewed SSH control socket changed.")
        result = _query(
            self._argv(("-O", "check")), timeout=5, env={**_client_env({}), "LC_ALL": "C"}
        )
        match = re.search(r"(?m)^Master running \(pid=([1-9][0-9]*)\)\r?$", result.stdout + "\n" + result.stderr)
        if match is None or _socket_version(self.socket) != version:
            raise SSHReviewUnavailable("The active SSH master could not be verified.")
        return int(match[1])

    @staticmethod
    def validate(socket: Path, host: str, user: str, port: int) -> None:
        if os.name != "posix" or not socket.is_absolute() or any(ch in str(socket) for ch in ("%", "$", "\n", "\r")):
            raise SSHReviewUnavailable("SSH review requires a private POSIX OpenSSH control socket.")
        if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]*\$?", user)
                or not re.fullmatch(r"[A-Za-z0-9:\[\]][A-Za-z0-9._:\[\]%-]*", host)
                or not isinstance(port, int) or not 1 <= port <= 65535):
            raise SSHReviewUnavailable("The configured SSH login cannot be bound to this review.")
        _require_private_directory(socket.parent)

    @classmethod
    def capture(cls, executable: str, socket: Path, host: str, user: str, port: int) -> SSHReviewRoute:
        cls.validate(socket, host, user, port)
        route = cls(str(Path(executable).resolve(strict=True)), socket, host, user, port, _socket_version(socket), 0)
        return cls(route.executable, socket, host, user, port, route.version, route._active_master())

    def require_current(self) -> None:
        if self._active_master() != self.master_pid:
            raise SSHReviewUnavailable("The approved SSH connection closed or was replaced.")

    def command(self, script: str, args: tuple[str, ...], values: dict[str, str]) -> list[str]:
        self.require_current()
        send_env = [part for name in sorted(values) for part in ("-o", f"SendEnv={name}")]
        remote = shlex.join((
            "exec", "/bin/bash", "--noprofile", "--norc", "-p", "-c", script, "hermes-review", *args,
        ))
        return [*self._argv(send_env), remote]


@dataclass(frozen=True)
class SSHReviewTarget:
    route: SSHReviewRoute
    server_address: str
    uid: str
    gid: str
    cwd: str
    directory_identity: str
    snapshots: tuple[str, ...]
    observation: str
    server_identity: str
    runtime_version: str

    @classmethod
    def capture(cls, route: SSHReviewRoute, cwd: str, snapshots: tuple[str, ...], *,
                values: dict[str, str], unset: tuple[str, ...]) -> SSHReviewTarget:
        runtime_version = _runtime_version(values, unset)
        raw = _query(route.command(_PROBE, (cwd, *snapshots), {}), timeout=10, env=_client_env({})).stdout
        fields = raw.splitlines()
        if (len(fields) != 6 + len(snapshots) or not fields[4].startswith("/")
                or not all(re.fullmatch(r"[0-9]+", field) for field in fields[2:4])):
            raise SSHReviewUnavailable("SSH did not report the expected Linux working directory and account identity.")
        connection, boot_id, uid, gid, physical_cwd, directory_identity, *_ = fields
        try:
            client, client_port, server, server_port = connection.split()
            ipaddress.ip_address(client)
            ipaddress.ip_address(server)
            if not all(text.isascii() and text.isdecimal() and 1 <= int(text) <= 65535
                       for text in (client_port, server_port)):
                raise ValueError("invalid SSH port")
        except ValueError as exc:
            raise SSHReviewUnavailable("The remote shell did not report a verifiable SSH transport.") from exc
        identity = "\n".join((connection, boot_id, uid, gid)) + "\n"
        return cls(
            route=route, server_address=server, uid=uid, gid=gid, cwd=physical_cwd,
            directory_identity=directory_identity, snapshots=snapshots,
            observation=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            server_identity=hashlib.sha256(identity.encode("utf-8")).hexdigest(), runtime_version=runtime_version,
        )

    def details(self) -> dict:
        return {
            "ssh_host": self.route.host,
            "ssh_server_address": self.server_address,
            "ssh_port": self.route.port,
            "ssh_user": self.route.user,
            "uid": self.uid,
            "gid": self.gid,
            "working_directory": self.cwd,
            "directory_identity": self.directory_identity,
            "ssh_connection_version": _digest([self.route.version, self.route.master_pid, self.server_identity]),
            "shell_state_version": _digest([self.observation, self.snapshots]),
            "forwarded_environment_version": self.runtime_version,
        }

    def exec_command(self, script: str, *, values: dict[str, str],
                     unset: tuple[str, ...]) -> tuple[list[str], dict[str, str]]:
        if _runtime_version(values, unset) != self.runtime_version:
            raise SSHReviewUnavailable("The approved SSH command's forwarded environment changed.")
        return self.route.command(_EXECUTE, (self.observation, self.cwd, script, *self.snapshots), values), _client_env(values)

    def execute(self, command: str, cwd: str = "/", *, timeout: int = 10) -> dict:
        if cwd != "/":
            raise SSHReviewUnavailable("SSH process control requires absolute artifact paths.")
        return self._run_control(command, cwd, timeout=timeout)

    def inspect_script(self, command: str) -> dict:
        return self._run_control(command, self.cwd, timeout=5)

    def _run_control(self, command: str, cwd: str, *, timeout: int) -> dict:
        argv = self.route.command(_CONTROL, (self.server_identity, cwd, command), {})
        result = _query(argv, timeout=timeout, env=_client_env({}))
        return {"output": result.stdout, "returncode": result.returncode}
