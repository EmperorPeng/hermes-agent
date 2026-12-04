"""Host-local lifetime gate for restart-safe cron processes."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from hermes_cli.home_data_layout import ADELE_RUNTIME_DIR

_CRON_LOCK = "detached-cron.lock"


def _open_lock(root: Path, *, create: bool) -> int:
    directory = root / ADELE_RUNTIME_DIR
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory_fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError("Adele runtime directory must be private to its owner")
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(_CRON_LOCK, flags | (os.O_CREAT if create else 0), 0o600, dir_fd=directory_fd)
    finally:
        os.close(directory_fd)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise OSError("Adele detached cron lock must be a private regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def hold_detached_cron_worker(root: Path) -> None:
    """Hold a shared lease until this standalone worker process exits.

    The descriptor stays open across terminal ledger writes and Python teardown.
    It is closed on exec, and the OS closes it on exit including after a crash.
    The worker must verify its captured fleet generation after taking the lease.
    """
    import fcntl

    fd = _open_lock(root, create=True)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise


def detached_cron_worker_present(root: Path) -> bool:
    """Probe all cooperating detached cron workers under this host root."""
    if os.name != "posix":
        return False  # restart-safe detached cron processes are launched on Linux
    import fcntl

    try:
        fd = _open_lock(root, create=False)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False
