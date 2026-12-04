"""Bind a terminal review to an executable environment and directory."""

from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

from agent.estop import FleetExecutionBlocked, require_fleet_execution_version
from approval.dispatch_journal import TERMINAL_APPROVAL_LANE
from approval.staged_intent import digest
from approval.tool_intent import ToolApprovalSlot, ToolIntentError


def _file_version(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class TerminalExecution:
    """Recheck the fleet fence for launches, and consume an exact permit when required."""

    def __init__(self, command, env, env_type, *, fleet_version, task_id, session_id, background, timeout, pty,
                 verify_review_target):
        self._fleet_version = fleet_version
        self._approval = ToolApprovalSlot(lane=TERMINAL_APPROVAL_LANE)
        self._command = command
        self._env = env
        self._env_type = env_type
        self._task_id = task_id
        self._session_id = session_id
        self._background = background
        self._timeout = timeout
        self._pty = pty
        self._verify_review_target = verify_review_target

    @property
    def reviewed(self) -> bool:
        return self._approval.reviewed

    def require_current(self) -> None:
        try:
            require_fleet_execution_version(self._fleet_version)
        except FleetExecutionBlocked as exc:
            raise ToolIntentError(str(exc)) from exc

    def _local_details(self, cwd: str) -> dict:
        from terminal_backends.local import LocalEnvironment, _msys_to_windows_path

        if not isinstance(self._env, LocalEnvironment) or not self._env._session_id:
            raise ToolIntentError("The local terminal session could not be identified.")
        try:
            path = Path(_msys_to_windows_path(os.path.expanduser(cwd or self._env.cwd)))
            if not path.is_absolute():
                path = Path(_msys_to_windows_path(self._env.cwd)) / path
            resolved = path.resolve(strict=True)
            info = resolved.stat()
            if not stat.S_ISDIR(info.st_mode):
                raise ToolIntentError("The working directory must exist for this approval.")
            # The directory identity detects replacement without revoking approvals
            # simply because another process added an unrelated entry to the folder.
            snapshots = [[name, _file_version(Path(_msys_to_windows_path(name)))]
                         for name in self._env._shell_state_paths()]
        except (OSError, RuntimeError) as exc:
            raise ToolIntentError("The terminal's working directory or shell state could not be verified.") from exc
        return {
            "working_directory": str(resolved),
            "directory_identity": [info.st_dev, info.st_ino],
            "shell_state_version": digest([snapshots, self._env.env]),
        }

    def _target(self, cwd: str, *, prepare: bool = False):
        remote_target = None
        if self._env_type == "local":
            details = self._local_details(cwd)
        elif self._env_type == "docker":
            from terminal_backends.docker import DockerEnvironment
            from terminal_backends.docker_review import DockerReviewUnavailable

            if not isinstance(self._env, DockerEnvironment):
                raise ToolIntentError("The Docker terminal session could not be identified.")
            try:
                remote_target = self._env.review_target(cwd)
            except DockerReviewUnavailable as exc:
                raise ToolIntentError(str(exc)) from exc
            except (OSError, RuntimeError) as exc:
                raise ToolIntentError("The Docker endpoint or execution target could not be verified.") from exc
            details = remote_target.details()
        elif self._env_type == "ssh":
            from terminal_backends.ssh import SSHEnvironment
            from terminal_backends.ssh_review import SSHReviewUnavailable

            if not isinstance(self._env, SSHEnvironment):
                raise ToolIntentError("The SSH terminal session could not be identified.")
            try:
                remote_target = self._env.review_target(cwd, prepare=prepare)
            except SSHReviewUnavailable as exc:
                raise ToolIntentError(str(exc)) from exc
            except (OSError, RuntimeError) as exc:
                raise ToolIntentError("The SSH connection or remote target could not be verified.") from exc
            details = remote_target.details()
        else:
            raise ToolIntentError("This terminal backend cannot verify an exact target for human approval.")
        return ({
            "command": self._command,
            "backend": self._env_type,
            "terminal_session": self._env._session_id,
            "background": self._background,
            "timeout": None if self._background else self._timeout,
            "pty": self._pty,
            **details,
        }, remote_target)

    def review(self, cwd: str, description: str, keys: list[str]) -> dict:
        from approval.context import _approval_session_id, _approval_tool_call_id, _approval_turn_id

        try:
            self.require_current()
            details, _ = self._target(cwd, prepare=True)
            denial = self._approval.review(
                "terminal", details, description, "|".join(keys),
                session_id=self._session_id or _approval_session_id.get(),
                turn_id=_approval_turn_id.get(), tool_call_id=_approval_tool_call_id.get(),
                task_id=self._task_id or "",
            )
        except ToolIntentError as exc:
            denial = str(exc)
        except (OSError, sqlite3.Error, ValueError):
            denial = "The terminal approval could not be recorded."
        if denial:
            return {"approved": False, "description": description, "message": denial}
        return {"approved": True, "description": description, "user_approved": True}

    def launch(self, cwd: str, launch):
        self.require_current()
        if not self.reviewed:
            return launch(cwd, False, None)
        details, remote_target = self._target(cwd)

        def verify_target():
            self._verify_review_target(details["working_directory"], remote_target)
            self.require_current()
            if self._target(cwd)[0] != details:
                raise ToolIntentError("The terminal target changed before launch. Request a new review.")

        return self._approval.dispatch_verified(
            "terminal", details,
            lambda approved: launch(approved["working_directory"], True, remote_target),
            before_execute=verify_target,
        )
