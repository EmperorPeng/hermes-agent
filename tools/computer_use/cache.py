"""Age limits for the profile's optional screenshot and accessibility-tree copies."""

from contextlib import suppress

from agent.provider_media import MEDIA_CACHE_MAX_AGE_HOURS
from hermes_constants import get_hermes_home
from utils.files import unlink_files_older_than


_UUID_HEX = "[0-9a-f]" * 32
ELEMENT_FILES = f"elements_{_UUID_HEX}.json"
SCREENSHOT_FILES = f"computer_use_{_UUID_HEX}.*"


def expire_capture_files(directory, pattern):
    return unlink_files_older_than(directory, pattern, MEDIA_CACHE_MAX_AGE_HOURS * 3600)


def cleanup_capture_cache():
    """Sweep only Hermes capture filenames in each layout, without creating directories."""
    home = get_hermes_home().resolve()
    for relative, pattern in (("cache/computer_use", ELEMENT_FILES), ("computer_use_cache", ELEMENT_FILES),
                              ("cache/images", SCREENSHOT_FILES), ("image_cache", SCREENSHOT_FILES)):
        directory = home / relative
        with suppress(OSError, RuntimeError):
            if directory.resolve() == directory:
                expire_capture_files(directory, pattern)
