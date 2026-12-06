"""One transcript identity across Windows path spellings, without cursor arithmetic."""

from __future__ import annotations

import ntpath
import os
from pathlib import Path


# path_key of each absolute spelling seen, since a spelling's key never changes. The learner compares every chat
# file with every entry of its state, which on a computer with years of chats meant about 20 million calls and four
# minutes of a dry run (2026-12-05); remembered, each is one dictionary lookup. A relative spelling depends on the
# working folder and is never remembered.
_KEYS: dict[str, str] = {}
_KEYS_KEPT = 200_000


def path_key(value: str | os.PathLike[str]) -> str:
    """Cheap lexical identity; Windows extended drive and UNC paths stay openable."""
    name = value if type(value) is str else os.fspath(value)
    found = _KEYS.get(name)
    if found is not None:
        return found
    key = _path_key(name)
    if isinstance(name, str) and len(_KEYS) < _KEYS_KEPT and _absolute(_plain(name)):
        _KEYS[name] = key
    return key


def _absolute(name: str) -> bool:
    """Whether ``name`` means the same file from any working folder: on Windows, with its drive or share."""
    if os.name == "nt" or ntpath.splitdrive(name)[0] or name.startswith("\\\\"):
        return bool(ntpath.splitdrive(name)[0]) and ntpath.isabs(name)
    return os.path.isabs(name)


def _plain(name: str) -> str:
    """``name`` without a Windows extended-path prefix, as ``_path_key`` reads it."""
    if name[:8].casefold() == "\\\\?\\unc\\":
        return "\\\\" + name[8:]
    if name.startswith("\\\\?\\") and len(name) >= 6 and name[5] == ":":
        return name[4:]
    return name


def _path_key(name: str) -> str:
    name = _plain(name)
    if os.name == "nt" or ntpath.splitdrive(name)[0] or name.startswith("\\\\"):
        return ntpath.normcase(ntpath.abspath(name) if os.name == "nt" else ntpath.normpath(name))
    return os.path.normcase(os.path.abspath(name))


def same_log(left: str | os.PathLike[str], right: str | os.PathLike[str]) -> bool:
    if path_key(left) == path_key(right):
        return True
    if path_key(os.path.realpath(left)) == path_key(os.path.realpath(right)):
        return True
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


def unique_logs(logs: list[Path]) -> list[Path]:
    """Normal spelling first; avoid repeatedly learning a known physical alias."""
    found: list[Path] = []
    keys: set[str] = set()
    physical: set[tuple[int, int]] = set()
    for log in sorted(logs, key=lambda p: str(p).startswith("\\\\?\\")):
        key = path_key(log)
        if key in keys:
            continue
        try:
            status = log.stat()
            identity = (status.st_dev, status.st_ino)
            if status.st_ino and identity in physical:
                continue
            if status.st_ino:
                physical.add(identity)
        except OSError:
            pass
        found.append(log)
        keys.add(key)
    return found
