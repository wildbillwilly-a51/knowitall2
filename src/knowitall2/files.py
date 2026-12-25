"""Small file helpers shared across KnowItAll2."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import sys
import tempfile
import time
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterator, TypeVar

# On Windows a file cannot be replaced while another process has it open, and cannot be opened
# while it is being replaced; either side tries again for this long, and at least this often:
# on a busy disk a single try can take longer than the whole wait.
BUSY_SECONDS = 1.0
BUSY_TRIES = 20
# How long to wait for the process that is replacing a file. Replacing takes a few milliseconds;
# with a busy disk, over five seconds was measured (2026-12-24).
REPLACING_SECONDS = 10.0
# How long a file another program writes must stay missing before a new one is made in its place.
NEW_FILE_SECONDS = 1.0

_T = TypeVar("_T")


class FileBusy(OSError):
    """Another KnowItAll2 process kept a file for too long. The file is there; what it says is not known."""


def _while_busy(action: Callable[[], _T]) -> _T:
    """``action``, tried again with short pauses while Windows says the file is in use."""

    deadline = time.monotonic() + BUSY_SECONDS
    pause, tries = 0.005, 0
    while True:
        tries += 1
        try:
            return action()
        except PermissionError:
            if sys.platform != "win32" or (tries >= BUSY_TRIES and time.monotonic() >= deadline):
                raise
        time.sleep(pause)
        pause = min(pause * 2, 0.025)


@contextmanager
def changing(path: Path) -> Iterator[None]:
    """Hold ``path`` against every other KnowItAll2 process that replaces it, or looks again for it.

    Windows does not replace a file in one step: the old name goes first and the new one comes after, and on a
    busy disk the file is missing in between for tenths of a second (its newer "POSIX" rename has the same
    gap; both measured 2026-12-24). So whoever replaces a file holds this, and a reader that finds no file takes it
    and looks again: while it is held nobody is replacing the file, so a file still missing does not exist.

    Also held from reading a file until writing it back, so that no other change is lost in between. The same
    thread may take it again. ``FileBusy`` when another process keeps it. Elsewhere than on Windows a
    replacement is one step, and this does nothing.
    """

    if os.name != "nt":   # the system it runs on, also where a test acts as Windows (``sys.platform``)
        yield
        return
    kernel32 = _kernel32()
    # A named mutex: nothing is left on the disk, and Windows releases it when its process ends.
    place = os.path.normcase(os.path.join(_real_folder(os.path.dirname(os.path.abspath(path))), os.path.basename(path)))
    name = "Global\\knowitall2-file-" + hashlib.sha256(place.encode("utf-8", "surrogatepass")).hexdigest()
    deadline = time.monotonic() + REPLACING_SECONDS
    while not (handle := kernel32.CreateMutexW(None, False, name)):
        # Refused: a process with other rights (run as administrator) holds it, so the file is being replaced.
        if time.monotonic() >= deadline:
            raise FileBusy(errno.EBUSY, "the file is in use by another KnowItAll2 process", str(path))
        time.sleep(0.02)
    try:
        # 0: ours; 0x80: ours, from a process that ended while it held it.
        if kernel32.WaitForSingleObject(handle, int(max(0.0, deadline - time.monotonic()) * 1000)) not in (0, 0x80):
            raise FileBusy(errno.EBUSY, "the file is in use by another KnowItAll2 process", str(path))
        try:
            yield
        finally:
            kernel32.ReleaseMutex(handle)
    finally:
        kernel32.CloseHandle(handle)


@lru_cache(maxsize=256)
def _real_folder(folder: str) -> str:
    """One name for a folder however it is written (short names, links); kept, since asking Windows takes longer
    than all the rest of looking for a file that is not there, which some searches do each time."""

    return os.path.realpath(folder)


@lru_cache(maxsize=1)
def _kernel32():
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    for name, arguments, result in (
            ("CreateMutexW", [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR], wintypes.HANDLE),
            ("WaitForSingleObject", [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
            ("ReleaseMutex", [wintypes.HANDLE], wintypes.BOOL), ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL)):
        function = getattr(kernel32, name)
        function.argtypes, function.restype = arguments, result
    return kernel32


def _settled(path: Path, action: Callable[[], _T]) -> _T:
    """``action`` on ``path``; when the file is missing or in use, again once nobody is replacing it."""

    try:
        return action()
    except (FileNotFoundError, PermissionError):
        if sys.platform != "win32":
            raise
    # Through a link, it is the file it points to that is replaced.
    with changing(Path(os.path.realpath(path)) if os.path.islink(path) else path):
        return _while_busy(action)


def read_bytes(path: Path) -> bytes:
    """What is in a file another process may be replacing. ``FileNotFoundError`` only when there is no such file;
    any other ``OSError`` says it could not be read now, which is never the same as "nothing was saved"."""

    return _settled(path, Path(path).read_bytes)


def read_text(path: Path, *, errors: str | None = None) -> str:
    """The text of a file another process may be replacing, or that the user saved with a byte order mark; fails
    as ``read_bytes`` does."""

    return _settled(path, lambda: Path(path).read_text(encoding="utf-8-sig", errors=errors))


def is_file(path: Path) -> bool:
    """Whether ``path`` is a file, also at the moment another process is replacing it."""

    if Path(path).is_file():
        return True
    if sys.platform != "win32":
        return False
    try:
        return stat.S_ISREG(_settled(path, lambda: os.stat(path)).st_mode)
    except FileBusy:
        return True   # it is being replaced, so it is there
    except (OSError, ValueError):
        return False


def write_text_atomic(path: Path, text: str, *, follow_links: bool = True) -> None:
    """Write ``text`` exactly as given (line endings included) by atomic replacement.

    A symbolic link stays a link: the file it points to is written. With
    ``follow_links`` off, the link itself is replaced by the file instead, for
    places another party controls, such as a repository. On POSIX a file keeps
    its mode; a new one is readable only by the user.

    The text is on the disk before it replaces the file: a crash after a
    replace whose text was still in memory left seven files as zeros
    (2026-10-05, release-candidate review R-M3).
    """

    if follow_links and path.is_symlink():
        path = Path(os.path.realpath(path))
    _put(path, text, os.replace, follow_links=follow_links)


def write_text_over(path: Path, original: str, text: str) -> bool:
    """Write ``text`` to a file another program also writes, just read as ``original`` ("" when it was missing).

    False when the file holds something else after all: read it again and start from that. On Windows a file that
    Claude Code or Codex is replacing is missing for a moment too, and they do not hold ``changing``. Replacing it
    then would leave only KnowItAll2's part of their settings. So a missing file is looked for again for a while,
    and then only made, never replaced: Windows lets the other program finish first and refuses (seen 2026-12-25),
    or puts the other program's file over this one, which reading it back shows.
    """

    if os.name != "nt" or original:
        write_text_atomic(path, text)
        return True
    if path.is_symlink():
        path = Path(os.path.realpath(path))
    deadline = time.monotonic() + NEW_FILE_SECONDS
    while True:
        try:
            if os.stat(path).st_size:
                return False
            write_text_atomic(path, text)   # there, and empty
            return True
        except FileNotFoundError:
            pass
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    try:
        _put(path, text, os.rename)   # on Windows it fails when the file exists
        return read_bytes(path) == text.encode("utf-8")
    except (FileExistsError, FileNotFoundError):
        return False


def _put(path: Path, text: str, move: Callable[[str, Path], None], *, follow_links: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if sys.platform != "win32":
            try:
                current = os.stat(path) if follow_links else os.lstat(path)
                if stat.S_ISREG(current.st_mode):
                    os.chmod(temporary, stat.S_IMODE(current.st_mode))
            except FileNotFoundError:
                pass
        with changing(path):
            _while_busy(lambda: move(temporary, path))
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    if sys.platform != "win32":   # and the replace itself, which POSIX keeps in the folder
        try:
            folder = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
        except OSError:
            pass


def short_path(value: str) -> str | None:
    """Windows' short form of an existing path, or None where short names are unavailable."""

    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        get_short = ctypes.windll.kernel32.GetShortPathNameW
        get_short.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        get_short.restype = wintypes.DWORD
        size = get_short(value, None, 0)
        if not size:
            return None
        buffer = ctypes.create_unicode_buffer(size)
        return buffer.value if get_short(value, buffer, size) else None
    except (AttributeError, OSError):
        return None
