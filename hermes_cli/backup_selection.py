"""Portable file sets for a backup of one selected Hermes profile."""

from zipfile import ZipFile


SECTIONS = {
    "persona": ("SOUL.md",),
    "memory": ("memories/MEMORY.md", "memories/USER.md", "MEMORY.md", "USER.md"),
    "session-store": ("state.db",),
}
_PREFIX = b"hermes-profile-selection:"


def selection_comment(sections) -> bytes:
    return _PREFIX + b"1:" + ",".join(sorted(sections)).encode("ascii")


def archive_selection(archive: ZipFile) -> tuple[str, ...]:
    """Validate the declaration against every member before the import can write anything."""
    if not archive.comment.startswith(_PREFIX):
        return ()
    version, _, payload = archive.comment[len(_PREFIX):].partition(b":")
    sections = tuple(payload.decode("ascii").split(","))
    if version != b"1" or any(s not in SECTIONS for s in sections) or len(set(sections)) != len(sections):
        raise ValueError("Unknown or invalid Hermes backup selection")
    allowed = {name for section in sections for name in SECTIONS[section]}
    names = archive.namelist()
    if len(names) != len(set(names)) or set(names) - allowed:
        raise ValueError("Archive contains duplicate files or files outside the declared selection")
    if any(not set(names).intersection(SECTIONS[section]) for section in sections):
        raise ValueError("Archive is missing a selected data group")
    return sections
