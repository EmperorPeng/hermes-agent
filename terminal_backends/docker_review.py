"""Docker target snapshots and the guard that runs before a reviewed command."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from terminal_backends.remote_common import run_capture

_CLIENT_ROUTING_ENV = frozenset({
    "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "DOCKER_CONFIG",
})
_SHELL_STARTUP_ENV = frozenset({"BASH_ENV", "ENV", "CDPATH"})
_CLEAN_SHELL = ["-e", "BASH_ENV=", "-e", "ENV=", "-e", "CDPATH="]
_INSPECT_FIELDS = "\n".join("{{json ." + field + "}}" for field in (
    "Id", "Image", "State.StartedAt", "State.Running", "HostConfig.PidMode", "Config.User",
))

# Use the same fixed observation inside the launch as in the preview. The
# arguments are a directory and Hermes-owned snapshot filenames.
_OBSERVE = r"""
set -euo pipefail
observe() (
    builtin cd -P -- "$1"
    shift
    builtin printf '%s\n' "$PWD"
    command -p stat -Lc '%d:%i' -- . /proc/self/ns/pid
    command -p cat -- /proc/sys/kernel/random/boot_id
    command -p id -u
    command -p id -g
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
script="$2"
shift 2
actual="$(observe . "$@" | command -p sha256sum)"
if [[ "${actual%% *}" != "$expected" ]]; then
    builtin printf '%s\n' 'The reviewed Docker execution target changed.' >&2
    exit 126
fi
exec /bin/bash --noprofile --norc -c "$script"
"""
_CONTROL = r"""
set -euo pipefail
[[ "$(command -p stat -Lc '%d:%i' -- /proc/self/ns/pid)" == "$1" ]]
[[ "$(command -p cat -- /proc/sys/kernel/random/boot_id)" == "$2" ]]
[[ "$(command -p id -u)" == "$3" && "$(command -p id -g)" == "$4" ]]
eval "$5"
"""


class DockerReviewUnavailable(RuntimeError):
    """The Docker daemon, container, or execution context cannot be pinned."""


def _query(argv: list[str], *, env: dict[str, str]) -> str:
    try:
        result = run_capture(argv, timeout=10, check=True, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise DockerReviewUnavailable("Could not verify the Docker execution target.") from exc
    return result.stdout


def _daemon_endpoint(executable: str) -> str:
    # If DOCKER_CONTEXT is set it takes precedence over DOCKER_HOST. Resolve the
    # context once and use its actual local endpoint in every later invocation.
    ambient_env = dict(os.environ)
    context = ambient_env.get("DOCKER_CONTEXT")
    endpoint = ambient_env.get("DOCKER_HOST") if not context else None
    if not endpoint:
        route = [executable, "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]
        endpoint = _query([*route, *([context] if context else [])], env=ambient_env).strip()
    if endpoint.startswith("unix:///"):
        path = Path(endpoint.removeprefix("unix://")).resolve(strict=True)
        if stat.S_ISSOCK(path.stat().st_mode):
            return "unix://" + path.as_posix()
    if os.name == "nt" and re.fullmatch(r"npipe:////\./pipe/[A-Za-z0-9._-]+", endpoint):
        return endpoint
    raise DockerReviewUnavailable("Docker review requires a verifiable local Docker socket or named pipe.")


def _runtime_fingerprint(env: dict[str, str], unset: tuple[str, ...]) -> str:
    if (_CLIENT_ROUTING_ENV | _SHELL_STARTUP_ENV).intersection(env):
        raise DockerReviewUnavailable("Docker routing or shell startup variables cannot be forwarded in this review.")
    payload = json.dumps([env, unset], sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def _client_env(values: dict[str, str]) -> dict[str, str]:
    return {**{name: value for name, value in os.environ.items() if name not in _CLIENT_ROUTING_ENV}, **values}


@dataclass(frozen=True)
class DockerReviewTarget:
    executable: str
    endpoint: str
    engine_id: str
    container_id: str
    image_id: str
    started_at: str
    user: str
    cwd: str
    directory_identity: str
    pid_namespace: str
    boot_id: str
    uid: str
    gid: str
    observation: str
    snapshots: tuple[str, ...]
    runtime_version: str

    @classmethod
    def capture(cls, executable: str, container: str, cwd: str, snapshots: tuple[str, ...], *,
                forwarded: dict[str, str], unset: tuple[str, ...]) -> DockerReviewTarget:
        executable = str(Path(executable).resolve(strict=True))
        if "podman" in Path(executable).name.lower():
            raise DockerReviewUnavailable("Podman target verification is unavailable.")
        if not re.fullmatch(r"[0-9a-f]{12,64}", container):
            raise DockerReviewUnavailable("The active Docker container could not be identified.")
        if not cwd.startswith("/") or any(ord(ch) < 32 for ch in cwd):
            raise DockerReviewUnavailable("Docker review requires an absolute container working directory.")
        runtime_version = _runtime_fingerprint(forwarded, unset)
        endpoint = _daemon_endpoint(executable)
        prefix = [executable, "--host", endpoint]
        client_env = _client_env({})
        engine_id = _query([*prefix, "info", "--format", "{{.ID}}"], env=client_env).strip()
        if not re.fullmatch(r"[A-Za-z0-9:_-]{8,128}", engine_id):
            raise DockerReviewUnavailable("The Docker daemon did not report an identity.")
        raw = _query([*prefix, "container", "inspect", "--format", _INSPECT_FIELDS, container], env=client_env)
        try:
            full_id, image, started, running, pid_mode, user = (json.loads(line) for line in raw.splitlines())
        except ValueError as exc:
            raise DockerReviewUnavailable("Docker did not report a verifiable container identity.") from exc
        if (not isinstance(full_id, str) or not re.fullmatch(r"[0-9a-f]{64}", full_id)
                or not full_id.startswith(container) or running is not True or not started
                or pid_mode not in ("", "private")):
            raise DockerReviewUnavailable("Docker review requires the running container's own PID namespace.")
        observation = _query(
            [*prefix, "exec", "-w", "/", *_CLEAN_SHELL, full_id, "/bin/bash",
             "--noprofile", "--norc", "-p", "-c", _PROBE, "hermes-review", cwd, *snapshots],
            env=client_env,
        )
        fields = observation.splitlines()
        if (len(fields) != 6 + len(snapshots) or not fields[0].startswith("/")
                or not all(re.fullmatch(r"[0-9]+", field) for field in fields[4:6])):
            raise DockerReviewUnavailable("Docker did not report a verifiable working directory and shell state.")
        physical_cwd, directory_identity, namespace, boot_id, uid, gid, *_ = fields
        return cls(
            executable=executable, endpoint=endpoint, engine_id=engine_id, container_id=full_id,
            image_id=image, started_at=started, user=user, cwd=physical_cwd,
            directory_identity=directory_identity, pid_namespace=namespace, boot_id=boot_id, uid=uid, gid=gid,
            observation=hashlib.sha256(observation.encode("utf-8")).hexdigest(),
            snapshots=snapshots, runtime_version=runtime_version,
        )

    def details(self) -> dict:
        return {
            "docker_endpoint": self.endpoint,
            "docker_daemon": self.engine_id,
            "container_id": self.container_id,
            "container_image": self.image_id,
            "container_started_at": self.started_at,
            "container_user": self.user,
            "uid": self.uid,
            "gid": self.gid,
            "working_directory": self.cwd,
            "directory_identity": self.directory_identity,
            "shell_state_version": hashlib.sha256(
                json.dumps([self.observation, self.snapshots], ensure_ascii=True).encode("ascii")
            ).hexdigest(),
            "forwarded_environment_version": self.runtime_version,
        }

    def exec_command(self, script: str, flags: list[str], *, has_stdin: bool,
                     forwarded: dict[str, str], unset: tuple[str, ...]) -> tuple[list[str], dict[str, str]]:
        if _runtime_fingerprint(forwarded, unset) != self.runtime_version:
            raise DockerReviewUnavailable("The approved Docker command's forwarded environment changed.")
        prefix = [self.executable, "--host", self.endpoint, "exec", "-w", self.cwd]
        if has_stdin:
            prefix.append("-i")
        return (
            [*prefix, *flags, *_CLEAN_SHELL, self.container_id, "/bin/bash", "--noprofile",
             "--norc", "-p", "-c", _EXECUTE, "hermes-review", self.observation, script, *self.snapshots],
            _client_env(forwarded),
        )

    def execute(self, command: str, cwd: str = "/", *, timeout: int = 10) -> dict:
        """Read receipts or control a tracked process in its original container."""
        if cwd != "/":
            raise DockerReviewUnavailable("Docker process control requires the container root directory.")
        return self._run_control(command, cwd, timeout=timeout)

    def inspect_script(self, command: str) -> dict:
        return self._run_control(command, self.cwd, timeout=5)

    def _run_control(self, command: str, cwd: str, *, timeout: int) -> dict:
        # The control script only reads or signals within the verified original
        # process namespace. No user launch grant or shell snapshot is replayed.
        argv = [
            self.executable, "--host", self.endpoint, "exec", "-w", cwd, *_CLEAN_SHELL,
            self.container_id, "/bin/bash", "--noprofile", "--norc", "-p", "-c", _CONTROL,
            "hermes-process-control", self.pid_namespace, self.boot_id, self.uid, self.gid, command,
        ]
        try:
            result = run_capture(argv, timeout=timeout, check=True, env=_client_env({}))
        except (OSError, subprocess.SubprocessError) as exc:
            raise DockerReviewUnavailable("Could not reach the original Docker process namespace.") from exc
        return {"output": result.stdout, "returncode": result.returncode}
