"""Shared connection for the machine-local Adele approval journal."""

from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

from hermes_cli.home_data_layout import ADELE_RUNTIME_DIR
from hermes_cli.sqlite_util import open_db
from hermes_constants import get_default_hermes_root


def _journal_path(root: Path, *, create: bool) -> Path | None:
    directory = root / ADELE_RUNTIME_DIR
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        info = directory.lstat()
    except FileNotFoundError:
        if create:
            raise
        return None
    if not stat.S_ISDIR(info.st_mode) or (
        os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077)
    ):
        raise OSError("The approval journal directory is not private.")
    path = directory / "write-approvals.db"
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not create:
            return None
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("The approval journal is not a regular file.")
    return path


def open_intent_journal(initialize, *, root: Path | None = None):
    path = _journal_path((root or get_default_hermes_root()).resolve(), create=True)
    return open_db(path, db_label="Adele approvals", synchronous_full=True, initialize=initialize)


def read_intent_journal(root: Path) -> sqlite3.Connection | None:
    path = _journal_path(root, create=False)
    if path is None:
        return None
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=0.05)
    conn.row_factory = sqlite3.Row
    return conn
