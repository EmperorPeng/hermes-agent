"""Host-local lifetime gates for separately launched Hermes workers."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from hermes_cli.home_data_layout import ADELE_RUNTIME_DIR

_WORKER_LOCKS = {
    "cron": "detached-cron.lock", "kanban": "kanban-client.lock", "codex": "codex-usage.lock",
}


def _open_lock(root: Path, worker: str, *, create: bool) -> int:
    directory = root / ADELE_RUNTIME_DIR
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory_fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError("Adele runtime directory must be private to its owner")
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(_WORKER_LOCKS[worker], flags | (os.O_CREAT if create else 0), 0o600, dir_fd=directory_fd)
    finally:
        os.close(directory_fd)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise OSError("Adele worker lock must be a private regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def hold_worker_lifetime(root: Path, worker: str) -> None:
    """Hold a shared lease until this standalone worker process exits.

    The descriptor stays open across terminal ledger writes and Python teardown.
    It is closed on exec, and the OS closes it on exit including after a crash.
    The worker must verify its captured fleet generation after taking the lease.
    """
    if os.name != "posix":
        return  # the current Adele recovery control is POSIX-only
    import fcntl

    fd = _open_lock(root, worker, create=True)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise


def detached_workers_present(root: Path) -> dict[str, bool]:
    """Probe each supported group of separately launched workers."""
    return {worker: _worker_present(root, worker) for worker in _WORKER_LOCKS}


def _worker_present(root: Path, worker: str) -> bool:
    if os.name != "posix":
        return False
    import fcntl

    try:
        fd = _open_lock(root, worker, create=False)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False
