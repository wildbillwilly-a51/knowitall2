"""Updates that come by themselves: notice a new version, and put it in when it is safe.

At most every six hours the computer looks for a new version in the release
repository its KnowItAll2 clone came from. It only downloads Git's record of
what is there (``git fetch``) and reads the version number from it; the
folder is not changed. When a newer version is there, the usual update
(``update.run``: forward only, back to the old version if the new one does not
start) puts it in, started in the background:

- by itself, when updates are automatic (the default) and nothing is in the
  way: no update or learning run is going on, and Codex is closed, because its
  settings can only change while it is closed. After a day of waiting for
  Codex, the update goes in anyway and says what is left to do. A version that
  could not be put in is tried again by itself once a day, not at every check;
- when the user presses "Update now" in the app; or
- when the server's admin asks from the dashboard ("Update all computers").
  The server can only ask: what goes in is always the next version of this
  computer's own release repository, never something the server names. Each
  request is acted on once. If automatic updates are off, the computer
  checks its release repository and waits for local approval.

Only the installed copy updates itself: the clone in the data home (``app``).
A developer's checkout, or any other copy, never does.

Several processes look (the learning wakeup, syncs, the app): one decides at a
time, the state file changes under a short lock, and the update itself holds
the update lock while it runs (``update.UPDATE_LOCK``).
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from . import __version__, journal
from .files import read_text, write_text_atomic
from .paths import HOME_ENVIRONMENT_VARIABLE, data_home
from .update import FINISHING_ENV, cut_short, git_environment, run_program

CHECK_FILE = "update-check.json"
STATE_FILE = "update-state.json"
SETTINGS_FILE = "update-settings.json"
LOG_FILE = "update-last.log"
# Held while one process decides whether to start an update (others leave it to that one).
DECIDE_LOCK = "update-decide.lock"
# Held for each change to the state file, which several processes change.
STATE_LOCK = "update-state.lock"
# How often the release repository is asked whether there is a new version.
CHECK_EVERY = timedelta(hours=6)
# How long an automatic update waits for Codex to be closed before it goes in anyway.
CODEX_WAIT = timedelta(hours=24)
# A version that could not be put in is tried again by itself after this long (the user can try at once).
RETRY_FAILED = timedelta(hours=24)
# An update that was cut short is finished by itself, tried again after this long: until then the computer may hold
# files of two versions, or settings of the old one.
RETRY_CUT_SHORT = timedelta(hours=1)
# A background update that started this recently, and has not taken the update lock yet, is still starting.
STARTING = timedelta(minutes=2)
# While a request waits (for learning to finish), the release repository is asked again at most this often.
REQUEST_RECHECK = timedelta(minutes=10)
# Requests already acted on, kept so the server's (sent again for a week) is not acted on twice.
ACTED_KEPT = 20
# A request this computer could not act on for this long is dropped (the server stops sending it then too).
REQUEST_KEPT = timedelta(days=7)
# Why an update was started.
WHY = ("automatic", "asked", "server")
_VERSION = re.compile(r'__version__ = "([^"]+)"')
_SETUP_PYTHON = re.compile(r"^SETUP_PYTHON = (.+)$", re.MULTILINE)


def installed_root() -> Path | None:
    """The installed KnowItAll2's Git clone (``<data home>/app``) when this code runs from it; else None."""

    from .update import checkout_root

    root = checkout_root()
    return root if root is not None and _same(root, data_home() / "app") else None


def automatic() -> bool:
    """Whether new versions go in by themselves (the default) or wait for the user. A choice that was saved and
    cannot be read counts as "ask": the user may have made it."""

    try:
        found = json.loads(read_text(data_home() / SETTINGS_FILE))
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return isinstance(found, dict) and found.get("automatic") is not False


def set_automatic(on: bool) -> None:
    """Keep the choice; ``OSError`` when it could not be saved, so nobody is told it was."""

    write_text_atomic(data_home() / SETTINGS_FILE, json.dumps({"automatic": bool(on)}, indent=2) + "\n")


def check(*, force: bool = False, now: datetime | None = None, runner: Callable[..., Any] = run_program
          ) -> dict[str, Any]:
    """Whether a newer version is in the release repository; asks it at most every six hours unless forced."""

    now = now or datetime.now(timezone.utc)
    found = _read(CHECK_FILE)
    checked = _moment(found.get("checked_at"))
    if (not force and found.get("current") == __version__ and checked is not None
            and bool(found.get("cut_short")) == (cut_short() is not None)
            and timedelta(0) <= now - checked < CHECK_EVERY):
        return found
    result: dict[str, Any] = {"checked_at": _iso(now), "current": __version__, "available": None, "commit": None,
                              "reason": None}
    root = installed_root()
    if root is None:
        result.update(reason="This copy of KnowItAll2 is not the installed one, so it does not update itself.",
                      lasting=True)
    else:
        _ask_repository(root, result, runner)
    _write(CHECK_FILE, result)
    return result


def _ask_repository(root: Path, result: dict[str, Any], runner: Callable[..., Any]) -> None:
    environment = git_environment(unattended=True)

    def git(*arguments: str, timeout: int = 60) -> subprocess.CompletedProcess:
        return runner(["git", "-C", str(root), *arguments], capture_output=True, text=True, timeout=timeout,
                      env=environment, **_quiet())

    def version_of(commit: str) -> str:
        match = _VERSION.search(git("show", f"{commit}:src/knowitall2/__init__.py").stdout or "")
        return match.group(1) if match else commit[:12]

    try:
        if earlier := cut_short():
            # Its version is on this computer already: it is finished first, whether the repository answers or not.
            result.update(available=version_of(earlier["to"]), commit=earlier["to"], cut_short=True)
            return
        fetched = git("fetch", "--quiet", timeout=120)
        if fetched.returncode != 0:
            result["reason"] = f"The release repository could not be reached: {_last(fetched.stderr) or 'no answer'}"
            return
        head = git("rev-parse", "HEAD").stdout.strip()
        upstream = git("rev-parse", "--verify", "--quiet", "@{upstream}^{commit}").stdout.strip()
        if not upstream:
            result.update(reason="This copy has no release repository to update from.", lasting=True)
            return
        if not head or upstream == head:
            return
        if git("merge-base", "--is-ancestor", head, upstream).returncode != 0:
            result.update(reason="The release repository's version does not follow this one, so it is not put in.",
                          lasting=True)
            return
        result.update(available=version_of(upstream), commit=upstream)
    except (OSError, subprocess.SubprocessError) as exc:
        result["reason"] = f"Git could not be run to look for a new version: {exc}"


def in_progress() -> bool:
    """Whether an update is putting a version in now, or was just started to (learning waits for it)."""

    if os.environ.get(FINISHING_ENV) == "1":
        return False   # this process is the update's own finishing step (``update._run``)
    # A person's own ``update.py`` holds the update lock without a note in the state file.
    return _update_lock_busy() or _running(_read(STATE_FILE)) is not None


def status() -> dict[str, Any]:
    """What this computer knows about updates, for its app and for the server's dashboard."""

    found = _read(CHECK_FILE)
    state = _read(STATE_FILE)
    fresh = found.get("current") == __version__
    available = found.get("available") if fresh else None
    request = _pending(state)
    auto = automatic()
    return {
        "requested": {"at": request.get("at"), "by": request.get("by")} if request else None,
        "current": __version__,
        "installed": installed_root() is not None,
        "available": available,
        "cut_short": bool(available and found.get("cut_short") and cut_short()),
        "checked_at": found.get("checked_at") if fresh else None,
        "reason": found.get("reason") if fresh else None,
        "automatic": auto,
        "confirm_locally": bool(request and not auto and not _local(request)),
        "running": _running(state),
        "last": state.get("last") if isinstance(state.get("last"), dict) else None,
        "waiting_for_codex": bool(available and state.get("codex_waiting_since")),
        # The server's requests this computer took up, so the dashboard knows which were answered (by id, not by
        # comparing this computer's clock with the server's).
        "acted": [item for item in _acted(state) if not item.startswith("local-")][-5:],
    }


def note_request(answer: object) -> None:
    """Keep the server's request to update (in its answer to this computer's report), to act on once."""

    if not isinstance(answer, dict):
        return
    asked = answer.get("update")
    if not isinstance(asked, dict) or not re.fullmatch(r"upd-[0-9a-f]{1,16}", str(asked.get("request", ""))):
        return
    request = {"id": asked["request"][:64], "at": str(asked.get("at") or "")[:40],
               "by": str(asked.get("by") or "")[:80], "noted_at": _iso(datetime.now(timezone.utc))}

    def change(state: dict[str, Any]) -> None:
        current = _pending(state)
        if request["id"] in _acted(state) or (current and (current["id"] == request["id"] or _local(current))):
            return
        state["request"] = request

    _change_state(change)


def maybe_update(*, asked: bool = False, now: datetime | None = None, launcher: Callable[..., Any] = subprocess.Popen,
                 runner: Callable[..., Any] = run_program, codex_running: Callable[[], bool] | None = None,
                 learning: Callable[[], bool] | None = None) -> str | None:
    """Start the update in the background when it should go in now; what started it, or None. Never raises."""

    from .learning.state import LockBusy, RunLock

    try:
        if installed_root() is None:
            return None
        if asked:
            _ask(now or datetime.now(timezone.utc))
        # One process decides at a time; another that finds it deciding leaves it to that one. Only taking this
        # lock counts as "busy": a wait for the state file's lock that ran out is a problem, said as one.
        deciding = RunLock(data_home() / DECIDE_LOCK)
        try:
            deciding.__enter__()
        except LockBusy:
            return None
        try:
            return _decide(now=now or datetime.now(timezone.utc), launcher=launcher, runner=runner,
                           codex_running=codex_running, learning=learning)
        finally:
            deciding.__exit__()
    except Exception as exc:  # an update check never breaks a sync, the app or the learning wakeup
        journal.problem("update", f"could not check for a new version: {exc}")
        return None


def _decide(*, now: datetime, launcher: Callable[..., Any], runner: Callable[..., Any],
            codex_running: Callable[[], bool] | None, learning: Callable[[], bool] | None) -> str | None:
    state = _read(STATE_FILE)
    request = _pending(state)
    noted = _moment((request or {}).get("noted_at"))
    if request is not None and noted is not None and now - noted >= REQUEST_KEPT:
        _change_state(lambda changed: _act(changed, request["id"]))   # a week old: dropped, as the server does
        request = None
    why = None
    if request and _local(request):
        why = "asked"
    elif automatic():
        why = "server" if request else "automatic"
    # A request most likely follows a new release, so it looks again now rather than within six hours: only a check
    # made after the request was noted can answer it (and while it waits for learning, at most every ten minutes).
    last_check = _moment(_read(CHECK_FILE).get("checked_at"))
    fresh = (last_check is not None and noted is not None and last_check >= noted
             and timedelta(0) <= now - last_check < REQUEST_RECHECK)
    found = check(force=request is not None and not fresh, now=now, runner=runner)
    if not found.get("available"):
        if request is not None and (not found.get("reason") or found.get("lasting")):
            # Nothing newer, or a problem that does not go away by itself: the request is answered. One the check
            # could not answer (the release repository was not reached) waits for the next check.
            _change_state(lambda changed: _act(changed, request["id"]))
        if state.get("codex_waiting_since"):
            _change_state(lambda changed: changed.pop("codex_waiting_since", None))
        return None
    finishing = bool(found.get("cut_short"))
    if why is None and finishing:
        # Its version was let in before it was cut short, so finishing it needs no new answer; a request from the
        # server's dashboard still waits for the user.
        why, request = "automatic", None
    if why is None or _running(state) or _update_lock_busy():
        return None
    if (learning or _learning_busy)():
        # Learning runs the code the update replaces: the update waits for it, and a request stays until then.
        return None
    if why == "automatic":
        # Every start is noted before the update runs, so one that failed, or died before it could say so, is not
        # started again at every check: this version is tried again by itself tomorrow, or at once when asked.
        attempt = state.get("attempt") if isinstance(state.get("attempt"), dict) else {}
        tried_at = _moment(attempt.get("at"))
        if (tried_at is not None and attempt.get("commit") == found.get("commit")
                and timedelta(0) <= now - tried_at < (RETRY_CUT_SHORT if finishing else RETRY_FAILED)):
            return None
        if not finishing and (codex_running or _codex_running)():
            since = _moment(state.get("codex_waiting_since"))
            if since is None:
                _change_state(lambda changed: changed.update(codex_waiting_since=_iso(now)))
                return None
            if now - since < CODEX_WAIT:
                return None
    if why != "asked" and not finishing and not automatic():
        return None
    start(why, commit=found.get("commit"), request=request, now=now, launcher=launcher)
    return why


def _local(request: dict[str, Any]) -> bool:
    return str(request["id"]).startswith("local-")


def _ask(now: datetime) -> None:
    """Keep the local user's approval while the updater waits its turn."""

    def approve(state: dict[str, Any]) -> None:
        pending = _pending(state)
        if pending and not _local(pending):
            _act(state, pending["id"])  # the local request takes responsibility for this update
        state["request"] = {"id": f"local-{_iso(now)}", "at": _iso(now),
                            "by": "this computer's app", "noted_at": _iso(now)}

    _change_state(approve)


def start(why: str, *, commit: str | None = None, request: dict[str, Any] | None = None,
          now: datetime | None = None, launcher: Callable[..., Any] = subprocess.Popen) -> None:
    """Run ``knowitall2 update --background`` with the Python KnowItAll2 was set up with; its words go to a log."""

    now = now or datetime.now(timezone.utc)
    home = data_home()
    running = {"started_at": _iso(now), "from": __version__, "why": why, "commit": commit,
               "request": request}

    def begin(state: dict[str, Any]) -> None:
        state["running"] = running
        state["attempt"] = {"commit": commit, "at": _iso(now)}
        state.pop("codex_waiting_since", None)
        if request is not None:
            _act(state, request["id"])   # acted on once, whatever comes of it

    command = [_update_python(), "-B", "-P", "-m", "knowitall2", "update", "--background", "--why", why]
    with (home / LOG_FILE).open("w", encoding="utf-8") as log:
        options = dict(stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, cwd=str(home),
                       env=_environment(), close_fds=True)
        _change_state(begin)
        try:
            try:
                launcher(command, **options, **_background(breakaway=True))
            except PermissionError:
                # A job that does not allow leaving it (nothing started): the update is started inside it.
                launcher(command, **options, **_background(breakaway=False))
        except Exception:
            def undo(state: dict[str, Any]) -> None:
                state.pop("running", None)
                if request is not None:
                    _unact(state, request)   # nothing started: the request waits for the next check
            _change_state(undo)
            raise


def run_background(why: str) -> int:
    """``knowitall2 update --background``: the usual update, with what came of it kept for the app and the server."""

    from . import update
    from .learning.state import LockBusy, waiting_lock

    if why not in WHY:
        why = "automatic"
    # Waited for a moment: a process that only looks whether an update runs holds this lock while it looks.
    lock = waiting_lock(data_home() / update.UPDATE_LOCK, timeout=update.LOCK_WAIT)
    try:
        lock.__enter__()
    except LockBusy:
        # Another update is putting a version in; it records what comes of it. This one leaves everything as it is.
        print("Another KnowItAll2 update is running on this computer; it finishes the work.")
        return 0
    try:
        return _run_background(why)
    except OSError as exc:
        # The state file stayed locked before the update began: nothing was put in, so a request taken up for it
        # waits for the next check instead of being lost.
        journal.problem("update", f"the background update could not begin: {exc}")
        running = _read(STATE_FILE).get("running")
        request = running.get("request") if isinstance(running, dict) else None
        try:
            _change_state(lambda state: (state.pop("running", None),
                                         _unact(state, request) if isinstance(request, dict) else None))
        except OSError:
            pass
        return 1
    finally:
        lock.__exit__(None, None, None)


def _run_background(why: str) -> int:
    from . import update

    def claim(state: dict[str, Any]) -> dict[str, Any] | None:
        # Read and taken in one step under the state's lock, so another start cannot slip in between.
        running = state.get("running") if isinstance(state.get("running"), dict) else {}
        if _learning_busy():
            # A learning run started after the update was decided on: the update waits for it, and the user's or
            # the server's request is kept to act on after it.
            state.pop("running", None)
            state.pop("attempt", None)
            if isinstance(running.get("request"), dict):
                _unact(state, running["request"])
            return None
        state["running"] = {**running, "why": why, "pid": os.getpid(),
                            "started_at": running.get("started_at") or _iso(datetime.now(timezone.utc))}
        return running

    running = _change_state(claim)
    if running is None:
        print("A learning run started, so the update waits for it to finish.")
        return 0
    try:
        # Finishing an update that was cut short needs no new answer; putting in a newer version does.
        code = update._run(run_program, unattended=True, newer=why != "automatic" or automatic())
    except Exception as exc:
        print(f"KnowItAll2 could not be updated: {exc}")
        journal.problem("update", f"the background update failed: {exc}")
        code = 1
    sys.stdout.flush()
    last = {"at": _iso(datetime.now(timezone.utc)), "ok": code == 0, "from": __version__,
            "to": update.seen_version() or __version__, "why": why, "commit": running.get("commit"),
            "detail": _first_line(data_home() / LOG_FILE)}

    def done(state: dict[str, Any]) -> None:
        state.pop("running", None)
        state["last"] = last

    _change_state(done)
    return code


def _pending(state: dict[str, Any]) -> dict[str, Any] | None:
    request = state.get("request")
    if not isinstance(request, dict) or not request.get("id") or request.get("id") in _acted(state):
        return None
    return request


def _acted(state: dict[str, Any]) -> list[str]:
    found = state.get("acted")
    if isinstance(found, str):
        return [found]   # written as one id while 0.15.0 was being made
    return [item for item in found if isinstance(item, str)] if isinstance(found, list) else []


def _unact(state: dict[str, Any], request: dict[str, Any]) -> None:
    """Put a request taken up back to waiting (its update did not start)."""

    if request.get("id"):
        state["acted"] = [item for item in _acted(state) if item != request["id"]]
        state.setdefault("request", request)


def _act(state: dict[str, Any], request_id: str) -> None:
    acted = [item for item in _acted(state) if item != request_id]
    state["acted"] = (acted + [request_id])[-ACTED_KEPT:]
    if (state.get("request") or {}).get("id") == request_id:
        state.pop("request", None)


def _running(state: dict[str, Any]) -> dict[str, Any] | None:
    """The background update going on now, if one is (an update that died is not shown as running for ever)."""

    running = state.get("running")
    if not isinstance(running, dict):
        return None
    if _update_lock_busy():
        return running
    started = _moment(running.get("started_at"))
    if started is not None and timedelta(0) <= datetime.now(timezone.utc) - started < STARTING:
        return running
    return None


def _update_lock_busy() -> bool:
    from .learning.state import RunLock
    from .update import UPDATE_LOCK

    return RunLock(data_home() / UPDATE_LOCK).busy()


def _learning_busy() -> bool:
    """Whether learning, or conversation history's own pass, runs the code an update would replace."""

    from .conversation_store import folder
    from .conversation_work import LOCK_NAME
    from .learning.state import RunLock

    return RunLock().busy() or RunLock(folder() / LOCK_NAME).busy()


def _codex_running() -> bool:
    from .update import is_codex_running

    return is_codex_running()


def _change_state(change: Callable[[dict[str, Any]], Any]) -> Any:
    """Read, change and write the state file under its lock, so no process's change is lost to another's; returns
    what ``change`` returns. A lock that stays taken past the wait is an error, never "another update"."""

    from .learning.state import LockBusy, waiting_lock

    try:
        with waiting_lock(data_home() / STATE_LOCK, timeout=30):
            state = _read(STATE_FILE)
            result = change(state)
            _write(STATE_FILE, state)
            return result
    except LockBusy as exc:
        raise OSError(f"the update state stayed locked: {exc}") from None


def _update_python() -> str:
    """The Python KnowItAll2 was set up with, as the update script names it (the agents run with it, and the
    update sets them up again with the Python it runs with); else the console Python running this."""

    from .update import launcher_path

    try:
        found = _SETUP_PYTHON.search(launcher_path().read_text(encoding="utf-8"))
        python = ast.literal_eval(found.group(1)) if found else None
    except (OSError, ValueError, SyntaxError):
        python = None
    if isinstance(python, str) and Path(python).is_file():
        return python
    return _console_python()


def _console_python() -> str:
    """On Windows the console Python (``python.exe``), even when this runs in the windowless one the app uses.
    Started with a hidden console, its Git commands share it instead of each opening a window, which they would
    from ``pythonw.exe``, which has no console to share."""

    python = Path(sys.executable)
    if sys.platform == "win32" and python.name.casefold() == "pythonw.exe":
        console = python.with_name("python.exe")
        if console.is_file():
            return str(console)
    return sys.executable


def _environment() -> dict[str, str]:
    environment = dict(os.environ)
    package_parent = Path(__file__).resolve().parents[1]
    if package_parent.name == "src" and (package_parent.parent / "pyproject.toml").is_file():
        existing = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = str(package_parent) + (os.pathsep + existing if existing else "")
    environment.setdefault(HOME_ENVIRONMENT_VARIABLE, str(data_home()))
    environment["PYTHONIOENCODING"] = "utf-8"   # its words go to a log file: UTF-8, not the console's code page
    return environment


def _background(*, breakaway: bool) -> dict[str, Any]:
    if sys.platform != "win32":
        return {"start_new_session": True}
    # A hidden console, not none: Git and the other programs the update runs share it instead of each opening a
    # window of its own. Out of the starting process's job where allowed, so an agent that closes, and takes its
    # job's processes with it, does not stop the update halfway.
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    if breakaway:
        flags |= subprocess.CREATE_BREAKAWAY_FROM_JOB
    return {"creationflags": flags}


def _quiet() -> dict[str, Any]:
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}


def _read(name: str) -> dict[str, Any]:
    try:
        found = json.loads(read_text(data_home() / name))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _write(name: str, value: dict[str, Any]) -> None:
    try:
        write_text_atomic(data_home() / name, json.dumps(value, indent=2) + "\n")
    except OSError as exc:
        journal.problem("update", f"could not save {name}: {exc}")


def _first_line(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    for line in text.splitlines():
        if line.strip() and not line.startswith(("Running the update with", "The Python KnowItAll2 was set up")):
            return line.strip()[:300]
    return ""


def _last(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1][:300] if lines else ""


def _same(first: Path, second: Path) -> bool:
    try:
        return os.path.normcase(str(first.resolve())) == os.path.normcase(str(second.resolve()))
    except OSError:
        return False


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
