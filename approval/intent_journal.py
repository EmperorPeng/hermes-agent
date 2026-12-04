"""Shared connection for the machine-local Adele approval journal."""

from __future__ import annotations

import os
import stat

from hermes_cli.home_data_layout import ADELE_RUNTIME_DIR
from hermes_cli.sqlite_util import open_db
from hermes_constants import get_default_hermes_root


def open_intent_journal(initialize):
    directory = get_default_hermes_root().resolve() / ADELE_RUNTIME_DIR
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or (
        os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077)
    ):
        raise OSError("The approval journal directory is not private.")
    path = directory / "write-approvals.db"
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("The approval journal is not a regular file.")
    return open_db(path, db_label="Adele approvals", synchronous_full=True, initialize=initialize)
