"""Age limits for the profile's optional screenshot and accessibility-tree copies."""

from contextlib import suppress
import re
import stat
import time

from agent.provider_media import MEDIA_CACHE_MAX_AGE_HOURS
from hermes_constants import get_hermes_home
from utils.files import unlink_files_older_than


_UUID_HEX = "[0-9a-f]" * 32
ELEMENT_FILES = f"elements_{_UUID_HEX}.json"
SCREENSHOT_FILES = f"computer_use_{_UUID_HEX}.*"


def expire_capture_files(directory, pattern):
    from hermes_cli.config import load_config_readonly
    maximum = MEDIA_CACHE_MAX_AGE_HOURS * 60
    try:
        minutes = load_config_readonly()["computer_use"]["capture_cache"].get("max_age_minutes", maximum)
    except (KeyError, TypeError, AttributeError):
        minutes = maximum
    if type(minutes) is not int or not 1 <= minutes <= maximum:
        minutes = 1
    return unlink_files_older_than(directory, pattern, minutes * 60)


def _copy_directories():
    home = get_hermes_home().resolve()
    for relative, kind, pattern in (("cache/computer_use", "tree", ELEMENT_FILES),
                                    ("computer_use_cache", "tree", ELEMENT_FILES),
                                    ("cache/images", "image", SCREENSHOT_FILES), ("image_cache", "image", SCREENSHOT_FILES)):
        directory = home / relative
        with suppress(OSError, RuntimeError):
            if directory.resolve() == directory:
                yield directory, kind, pattern


def cleanup_capture_cache():
    """Sweep only Hermes capture filenames in each layout, without creating directories."""
    for directory, _, pattern in _copy_directories():
        expire_capture_files(directory, pattern)


def inspect_copies(*, kind=None, copy_id=None, purge=False):
    """Operate only on regular Hermes-owned files in the active profile, without reading their contents."""
    if copy_id is not None and not re.fullmatch("[0-9a-f]{32}", copy_id):
        raise ValueError("Supply the 32-character lowercase ID from cache status")
    copies, removed, errors = [], 0, 0
    now = time.time()
    for directory, file_kind, pattern in _copy_directories():
        if kind and file_kind != kind:
            continue
        for path in directory.glob(pattern):
            if file_kind == "image" and path.suffix not in (".jpg", ".png"):
                continue
            uid = path.stem.rsplit("_", 1)[-1]
            if copy_id and uid != copy_id:
                continue
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode):
                    continue
                if purge:
                    path.unlink()
                    removed += 1
                else:
                    copies.append({"id": uid, "kind": file_kind, "bytes": info.st_size,
                                   "age_seconds": max(0, int(now - info.st_mtime))})
            except FileNotFoundError:
                continue
            except OSError:
                errors += 1
    if purge:
        return {"removed": removed, "errors": errors}
    return {"count": len(copies), "bytes": sum(row["bytes"] for row in copies),
            "copies": sorted(copies, key=lambda row: (row["kind"], row["id"])), "errors": errors}
