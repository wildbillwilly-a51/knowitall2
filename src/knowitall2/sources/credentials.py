"""Where a linked source's credential comes from.

A credential is typed once into a file on this computer (``knowitall2 source credential <id>``), or read at every
use from the user's password manager by any command that prints it (``--command``), or from an environment
variable of the program that polls (``--env``). Only the command line sets it, never an agent's tool, so an agent
tool cannot make the poller run a program or bind a stored secret to a server of its choosing. Agents see whether a
credential is set and which program gives it, never its value. (A program the user's own account can run, an agent
with a shell on that account could run too: this keeps values out of what agents are shown, not out of reach of the
account itself.)
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .http import SourceError

COMMAND_SECONDS = 30
MAX_OUTPUT_BYTES = 64 * 1024
MAX_ERROR_BYTES = 16 * 1024
# cmd.exe reads these itself in a .cmd or .bat file's arguments, whatever the quoting.
_CMD_SPECIAL = re.compile(r'[%!^&|<>"\r\n]')


def spec(item: dict[str, Any]) -> dict[str, Any] | None:
    """The link's credential source, or None when none is set (links from before this kept only a typed file, and
    say so with ``credential_set``)."""

    found = item.get("credential")
    if isinstance(found, dict) and found.get("from") in ("typed", "command", "env"):
        return found
    return {"from": "typed"} if item.get("credential_set") else None


def checked(source: dict[str, Any]) -> dict[str, Any]:
    """A command or environment source, checked before it is saved. A command's program is found now and kept as
    its full path, so the app (whose PATH may differ from a terminal's) runs exactly this program."""

    kind = source.get("from")
    username = source.get("username")
    if username is not None:
        if not isinstance(username, str) or not username.strip() or ":" in username or _unprintable(username):
            raise SourceError("The username must be one line of text without a colon.")
        username = username.strip()
    if kind == "command":
        argv = source.get("argv")
        if (not isinstance(argv, list) or not argv or not all(isinstance(part, str) for part in argv)
                or not argv[0].strip() or any("\0" in part or "\n" in part or "\r" in part for part in argv)):
            raise SourceError("Give the command after --command, as the program and its arguments.")
        program = shutil.which(argv[0].strip())
        if program is None:
            raise SourceError(f"The program {argv[0]!r} was not found on this computer.")
        program = str(Path(program).resolve())
        if _batch(program) and any(_CMD_SPECIAL.search(part) for part in [program, *argv[1:]]):
            raise SourceError(f"{Path(program).name} is a Windows batch file, and its arguments hold a character "
                              "cmd.exe would read itself (% ! ^ & | < > or a quote). Run it through PowerShell "
                              "instead: --command powershell -NoProfile -Command \"...\".")
        result: dict[str, Any] = {"from": "command", "argv": [program, *argv[1:]]}
    elif kind == "env":
        name = source.get("name")
        if not isinstance(name, str) or not name.strip() or "=" in name or _unprintable(name):
            raise SourceError("Give the environment variable's name after --env.")
        result = {"from": "env", "name": name.strip()}
    else:
        raise SourceError("A credential is typed, or comes from a command or an environment variable.")
    if username:
        result["username"] = username
    return result


def _unprintable(text: str) -> bool:
    return any(ord(character) < 32 for character in text)


def _batch(program: str) -> bool:
    return os.name == "nt" and program.casefold().endswith((".cmd", ".bat"))


def describe(item: dict[str, Any], *, full: bool = True) -> str:
    """Where the credential comes from, never its value. ``full`` shows the whole command (on this computer); an
    agent is shown only the program's name."""

    found = spec(item)
    if found is None:
        return "no credential set"
    user = f", signing in as {found['username']}" if found.get("username") else ""
    if found["from"] == "command":
        shown = display(found["argv"]) if full else Path(found["argv"][0]).name
        return f"read at each use with {'`' + shown + '`' if full else shown}{user}"
    if found["from"] == "env":
        return f"read at each use from the environment variable {found['name']}{user}"
    return "typed, kept in a file on this computer"


def display(argv: list[str]) -> str:
    """The command as it would be typed: a part with a space or a quote is quoted (Windows paths stay readable)."""

    def shown(part: str) -> str:
        if part and not any(c.isspace() or c in "\"'`$" for c in part):
            return part
        return f'"{part}"' if '"' not in part else repr(part)

    return " ".join(shown(part) for part in argv)


def resolve(item: dict[str, Any], *, typed: Any, cwd: Path, seconds: float = COMMAND_SECONDS,
            check: bool = False) -> str:
    """The credential now. ``typed`` reads the typed file; a command runs once, unattended (no input), within
    ``seconds``. Errors never quote what a command printed; ``check`` (a user's terminal) shows its error output,
    with anything that looks like a secret removed."""

    found = spec(item)
    hint = "" if check else (f" Run `knowitall2 source credential {item['id']} --check` in a terminal to see why.")
    if found is None:
        raise SourceError(f"No credential is set for {item['id']}. Ask the user to run "
                          f"`knowitall2 source credential {item['id']}` in a terminal.")
    if found["from"] == "typed":
        return typed()
    if found["from"] == "env":
        value = os.environ.get(found["name"])
        if value is None:
            raise SourceError(f"The environment variable {found['name']} is not set where KnowItAll2 runs, so "
                              f"{item['name']} has no credential.")
        value = _one_value(value, f"The environment variable {found['name']}")
    else:
        value = _one_value(_run(found["argv"], seconds, cwd, check, hint), "The credential command")
    return f"{found['username']}:{value}" if found.get("username") else value


def _one_value(text: str, what: str) -> str:
    """The value exactly, without the one line ending a command prints after it."""

    value = text[:-2] if text.endswith("\r\n") else text[:-1] if text.endswith("\n") else text
    if not value.strip():
        raise SourceError(f"{what} gave an empty credential.")
    if any(character in value for character in "\r\n\0"):
        raise SourceError(f"{what} gave more than one line; it must give only the credential.")
    return value


def _read(stream: Any, limit: int, into: list[bytes]) -> None:
    try:
        into.append(stream.read(limit + 1))
    except (OSError, ValueError):
        into.append(b"")


def _run(argv: list[str], seconds: float, cwd: Path, check: bool, hint: str) -> str:
    seconds = max(1.0, min(float(seconds), COMMAND_SECONDS))
    windows = os.name == "nt"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if windows else 0
    cwd.mkdir(parents=True, exist_ok=True)
    job = _Job.make() if windows else None
    try:
        # On Windows it starts suspended, joins a job holding everything it starts, then runs.
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE if check else subprocess.DEVNULL, cwd=str(cwd),
                                   creationflags=flags | (_Job.SUSPENDED if job else 0),
                                   start_new_session=not windows, close_fds=True)
    except OSError as exc:
        if job:
            job.close()
        raise SourceError(f"The credential command could not start ({exc.__class__.__name__}).{hint}") from None
    if job:
        job.take(process)
    output: list[bytes] = []
    errors: list[bytes] = []
    readers = [threading.Thread(target=_read, args=(process.stdout, MAX_OUTPUT_BYTES, output), daemon=True)]
    if check:
        readers.append(threading.Thread(target=_read, args=(process.stderr, MAX_ERROR_BYTES, errors), daemon=True))
    for reader in readers:
        reader.start()
    try:
        return _wait(process, readers, output, errors, argv, seconds, check, hint, job)
    finally:
        if job:
            job.close()   # whatever the command left running ends with it
        for reader in readers:
            reader.join(2)   # their pipes close once everything holding them has ended
        for reader, stream in zip(readers, (process.stdout, process.stderr)):
            if not reader.is_alive() and stream is not None:
                stream.close()


def _wait(process: subprocess.Popen, readers: list[threading.Thread], output: list[bytes], errors: list[bytes],
          argv: list[str], seconds: float, check: bool, hint: str, job: "_Job | None") -> str:
    deadline = time.monotonic() + seconds
    try:
        readers[0].join(max(0.0, deadline - time.monotonic()))
        if readers[0].is_alive():
            raise subprocess.TimeoutExpired(argv, seconds)
        if len(output[0]) > MAX_OUTPUT_BYTES:
            _end(process, job)
            raise SourceError("The credential command printed far more than a credential.")
        process.wait(max(0.1, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        _end(process, job)
        raise SourceError(f"The credential command took longer than {seconds:g} seconds (it may be waiting for a "
                          f"password or an unlock, which it cannot ask for here), so it was stopped.{hint}") from None
    for reader in readers[1:]:
        reader.join(2)
    text = output[0] if output else b""
    if check and errors and errors[0].strip():
        _show(errors[0], text)   # only to a person at a terminal, never to a program reading this
    if process.returncode != 0:
        raise SourceError(f"The credential command failed (exit {process.returncode}).{hint}")
    try:
        return text.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SourceError("The credential command printed something that is not text.") from None


def _show(errors: bytes, value: bytes) -> None:
    """A command's own error output, for the user's terminal: its last lines, without the value or anything that
    looks like a secret."""

    import sys

    from ..secrets import redact

    if not _interactive():
        # A failing helper may print a secret it was handed, which no pattern recognizes: an agent never sees it.
        print("(The command's own error output is shown only when a person runs this in a terminal.)",
              file=sys.stderr)
        return
    text = errors[:MAX_ERROR_BYTES].decode("utf-8", errors="replace")
    secret = value.decode("utf-8", errors="replace").strip()
    if secret:
        text = text.replace(secret, "[credential]")
    lines = [redact(line)[:300] for line in text.splitlines() if line.strip()][-15:]
    print("The command said:\n  " + "\n  ".join(lines), file=sys.stderr)


def _interactive() -> bool:
    import sys

    try:
        return sys.stdin.isatty() and sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


def _end(process: subprocess.Popen, job: "_Job | None") -> None:
    """Stop a command and whatever it started (a password manager's helper may hold its output open, even after
    the command itself has ended)."""

    try:
        if job and job.held:
            job.stop()
        elif os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=10)
        else:
            os.killpg(process.pid, signal.SIGKILL)   # its own session: the whole group, even if it has ended
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(5)
    except subprocess.TimeoutExpired:
        pass


class _Job:
    """Windows: a job object holding a command and everything it starts, so all of it can be stopped (finding
    children by their parent misses one whose parent has already ended). Closing it ends what is left."""

    SUSPENDED = 0x00000004
    _KILL_ON_CLOSE = 0x00002000

    def __init__(self, kernel: Any, handle: int):
        self.kernel = kernel
        self.handle = handle
        self.held = False

    @classmethod
    def make(cls) -> "_Job | None":
        try:
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateJobObjectW.restype = wintypes.HANDLE
            kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                       wintypes.DWORD]
            kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]

            class Basic(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class Counts(ctypes.Structure):
                _fields_ = [(name, ctypes.c_uint64) for name in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount", "ReadTransferCount",
                    "WriteTransferCount", "OtherTransferCount")]

            class Extended(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", Counts),
                            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

            handle = kernel.CreateJobObjectW(None, None)
            if not handle:
                return None
            limits = Extended()
            limits.BasicLimitInformation.LimitFlags = cls._KILL_ON_CLOSE
            if not kernel.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                kernel.CloseHandle(handle)
                return None
            return cls(kernel, handle)
        except (OSError, AttributeError):
            return None

    def take(self, process: subprocess.Popen) -> None:
        """Put the (suspended) process in the job, then let it run; if it cannot join, it runs anyway and is
        stopped the older way."""

        import ctypes

        try:
            self.held = bool(self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)))
        finally:
            ntdll = ctypes.WinDLL("ntdll")
            ntdll.NtResumeProcess.argtypes = [ctypes.c_void_p]
            ntdll.NtResumeProcess(int(process._handle))

    def stop(self) -> None:
        self.kernel.TerminateJobObject(self.handle, 1)

    def close(self) -> None:
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = 0
