"""``knowitall2 update``: bring KnowItAll2 up to date the way it was installed, in one step.

Installed by giving a coding agent the repository address, KnowItAll2 is
updated by telling the agent "update KnowItAll2": the agent runs the update
script that setup writes into the data home (``update.py``), which runs this.

1. Download: ``git pull --ff-only`` in the KnowItAll2 clone. Local changes or
   a history that moved (not a fast-forward) stop the update, unchanged.
2. Finish with the new version's own code, in a fresh process:
   - refresh each agent that was set up, changing only what is out of date;
   - when Codex is running, change nothing in Codex's own settings or hook
     (they could be overwritten, and a changed hook needs trusting again);
     its KnowItAll2 instructions, which KnowItAll2 owns, are still refreshed;
   - refresh the app's shortcut and this update script;
   - run the health checks and say, in plain words, what changed and what
     the user needs to do.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import __version__, journal
from .files import read_text, write_text_atomic
from .paths import HOME_ENVIRONMENT_VARIABLE, data_home

LAUNCHER = "update.py"
VERSION_FILE = "installed-version"
UPDATE_LOCK = "update-run.lock"
FINISHING_ENV = "KNOWITALL2_UPDATING"
# Written just before the new version's files replace the old ones, and removed once the new version has finished
# its work (or the old one is back): found later, it says an update was cut short, and which version it was
# putting in, so the next update repairs the folder or finishes that work by itself.
UPDATE_MARK = "update-in-progress.json"
# How long to wait for the update lock: looking whether it is taken takes it for a moment, and that look is not
# another update.
LOCK_WAIT = 5.0
# Git's own lock in the folder, left by a Git that was stopped: older than this, no Git still works with it.
STALE_GIT_LOCK = 600.0
# The new version's finishing step, stopped after this long: while it runs, learning waits.
FINISH_LIMIT = 1800
_COMMIT = re.compile(r"[0-9a-f]{3,64}")
_VERSION = re.compile(r'__version__ = "([^"]+)"')
# Set while the update script runs itself again with the Python KnowItAll2 was set up with.
_RELAUNCHED = "KNOWITALL2_UPDATE_RELAUNCHED"
# What to do after the update added or changed Codex's KnowItAll2 hooks.
TRUST_HOOKS = "In Codex, type /hooks and trust the KnowItAll2 hooks it shows as new or changed."


def checkout_root() -> Path | None:
    """The Git clone this KnowItAll2 runs from, if it runs from one."""

    root = Path(__file__).resolve().parents[2]
    return root if (root / "pyproject.toml").is_file() and (root / ".git").exists() else None


def run_program(command: list[str], **options: Any) -> subprocess.CompletedProcess:
    """``subprocess.run``, with a time limit that also holds for the programs ``command`` starts.

    Git downloads through helper programs. On Windows ``subprocess.run`` stops only Git itself when the time is
    up, then waits without limit for the helpers to let go of the output it reads: one stalled download kept
    the update's locks, and with them learning, for ever. Here the output goes to files, which nothing waits
    for, and there the helpers are stopped too.
    """

    if not options.pop("capture_output", False):
        return subprocess.run(command, **options)
    from .learning.runner import STOP_WAIT, _job_for, _stop_tree

    timeout = options.pop("timeout", None)
    options.pop("text", None)
    options.setdefault("stdin", subprocess.DEVNULL)
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(command, stdout=output, stderr=errors, **options)
        job = _job_for(process) if sys.platform == "win32" else None
        try:
            process.wait(timeout)
        except BaseException:
            if sys.platform == "win32":
                _stop_tree(process, job)
            else:
                process.kill()
            try:
                process.wait(STOP_WAIT)
            except subprocess.SubprocessError:
                pass
            raise
        finally:
            if job is not None:
                job.close()
        texts = []
        for stream in (output, errors):
            stream.seek(0)
            texts.append(stream.read().decode("utf-8", errors="replace").replace("\r\n", "\n"))
    return subprocess.CompletedProcess(command, process.returncode, *texts)


def git_environment(*, unattended: bool) -> dict[str, str]:
    """What Git runs with: it never asks in a terminal and gives up on a connection that stalls. ``unattended``:
    it opens no sign-in window either, which nobody may be there to answer."""

    environment = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    environment.setdefault("GIT_HTTP_LOW_SPEED_LIMIT", "100")
    environment.setdefault("GIT_HTTP_LOW_SPEED_TIME", "60")
    if unattended:
        environment["GCM_INTERACTIVE"] = "never"
    return environment


def cut_short() -> dict[str, Any] | None:
    """The update that was cut short here, as its mark says (``from`` and ``to``: commits; ``back``: it was going
    back to ``to``; ``whole``: all files of ``to`` had gone in), or None."""

    try:
        found = json.loads(read_text(data_home() / UPDATE_MARK))
        ends = {name: str(found[name]) for name in ("from", "to")}
    except (OSError, ValueError, TypeError, KeyError):
        return None
    ends = {**ends, "back": found.get("back") is True, "whole": found.get("whole") is True}
    return ends if all(_COMMIT.fullmatch(ends[name]) for name in ("from", "to")) else None


def launcher_path() -> Path:
    return data_home() / LAUNCHER


def render_launcher() -> str:
    """The update script. It runs the update with the Python KnowItAll2 was set up with, whichever starts it.

    Agents start the MCP server and the hooks with that Python, and the update
    sets them up again with the Python it runs with: under another one (a
    ``python`` that is conda's, or another version) it would move every agent
    to it, and a changed Codex hook needs trusting again.
    """

    from .agents.base import server_launch

    launch = server_launch()
    lines = ['"""Generated by KnowItAll2 setup: updates KnowItAll2. Run it with Python 3.12 or later."""',
             "import os", "import subprocess", "import sys", "",
             "# The Python KnowItAll2 was set up with, which the agents run it with.",
             f"SETUP_PYTHON = {launch.command!r}",
             f"RELAUNCHED = os.environ.pop({_RELAUNCHED!r}, '')",
             "RUNNING = os.path.normcase(os.path.abspath(sys.executable))",
             "if not RELAUNCHED and RUNNING != os.path.normcase(SETUP_PYTHON):",
             "    if os.path.isfile(SETUP_PYTHON):",
             "        if not sys.argv[1:]:",
             "            print('Running the update with ' + SETUP_PYTHON + ', the Python KnowItAll2 was set up with.', "
             "flush=True)",
             f"        environment = dict(os.environ, {_RELAUNCHED}='1')",
             "        raise SystemExit(subprocess.run([SETUP_PYTHON, os.path.abspath(__file__), *sys.argv[1:]], "
             "env=environment).returncode)",
             "    print('The Python KnowItAll2 was set up with (' + SETUP_PYTHON + ') is no longer there, so this "
             "update uses ' + sys.executable + ' and sets up the agents with it.', flush=True)",
             ""]
    if "PYTHONPATH" in launch.env:
        lines.append(f"sys.path.insert(0, {launch.env['PYTHONPATH']!r})")
    if HOME_ENVIRONMENT_VARIABLE in launch.env:
        lines.append(f"os.environ.setdefault({HOME_ENVIRONMENT_VARIABLE!r}, {launch.env[HOME_ENVIRONMENT_VARIABLE]!r})")
    lines += ["from knowitall2.cli import main", "", 'raise SystemExit(main(["update", *sys.argv[1:]]))', ""]
    return "\n".join(lines)


def write_launcher() -> bool:
    """Write the update script into the data home; True if it changed."""

    text = render_launcher()
    path = launcher_path()
    try:
        if read_text(path) == text:
            return False
    except OSError:
        pass
    write_text_atomic(path, text)
    return True


def update_command() -> str:
    """How a person runs the update in a terminal on this computer (PowerShell on Windows), with its own Python."""

    from .agents.base import console_python

    if sys.platform == "win32":
        return f'& "{console_python()}" "{launcher_path()}"'
    return f"{shlex.quote(console_python())} {shlex.quote(str(launcher_path()))}"


def run(*, runner=run_program) -> int:
    """Download the new version, then finish with its code; one update at a time on this computer."""

    from .learning.state import LockBusy, waiting_lock

    try:
        with waiting_lock(data_home() / UPDATE_LOCK, timeout=LOCK_WAIT):
            return _run(runner)
    except LockBusy:
        print("Another KnowItAll2 update is running on this computer; let it finish. Nothing was changed.")
        return 1


def _run(runner, *, unattended: bool = False, newer: bool = True) -> int:
    """The update, with the update lock held. ``unattended``: nobody is there to answer a question. Without
    ``newer``, only an update that was cut short is finished: a newer version still waits for the user."""

    root = checkout_root()
    if root is None:
        print("This copy of KnowItAll2 was not installed from a Git clone, so it cannot update itself. "
              "Install it again by following docs/install-for-agents.md.")
        return 1
    environment = git_environment(unattended=unattended)

    def git(*arguments: str) -> subprocess.CompletedProcess:
        return runner(["git", "-C", str(root), *arguments], capture_output=True, text=True, timeout=180,
                      env=environment)

    def replace(commit: str) -> str | None:
        """Put ``commit``'s files in the folder; what went wrong, or None."""

        try:
            done = git("reset", "--hard", "--quiet", commit)
        except (OSError, subprocess.SubprocessError) as exc:
            return str(exc)
        return None if done.returncode == 0 else _last(done.stderr) or "Git did not say why"

    # Download first, check, then put the new files in (review 2026-10-24, F-32): a download cut short leaves
    # the folder as it was, and the files are replaced in one step that can be finished by running it again.
    # ``git pull`` did both at once, so a pull killed mid-checkout left a half-written folder that every later
    # update refused, with no way out given.
    mark = data_home() / UPDATE_MARK
    earlier = cut_short()
    try:
        if earlier:
            _clear_stale_git_lock(root)
        dirty = git("status", "--porcelain", "--untracked-files=no")
        if dirty.returncode != 0:
            print(f"KnowItAll2 could not check its folder {root}: {_last(dirty.stderr)}")
            return 1
        before = git("rev-parse", "HEAD").stdout.strip()
        # Git names the new version only once all its files are in. Still on the one before, the changes are the
        # cut-short update's own (its mark is written only for a folder without any); on the new one, or any
        # other, they are the user's.
        # So they are when every file had gone in and someone put the version before back by hand.
        halfway = earlier is not None and earlier["from"] == before and not earlier["whole"]
        if halfway and (dirty.stdout.strip() or earlier["back"]):
            if (problem := replace(earlier["to"])) and (earlier["back"] or replace(earlier["from"])):
                print(f"KnowItAll2 was not updated: an earlier update was cut short while it put version "
                      f"{earlier['to'][:12]} into {root}, and its files could not be repaired: {problem}\n"
                      + _finish_hint(root, earlier["to"]))
                journal.problem("update", f"an update cut short could not be repaired: {problem}")
                return 1
            print("An earlier update was cut short; its files are whole again.")
            before = git("rev-parse", "HEAD").stdout.strip()
        elif dirty.stdout.strip():
            print(_dirty_message(root, dirty.stdout))
            return 1
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"KnowItAll2 could not run Git to download the update: {exc}")
        return 1
    # Whole on the version it was putting in: that version still has to start and finish its work.
    unfinished = earlier if earlier and not earlier["back"] and earlier["to"] == before else None
    if unfinished is None:
        mark.unlink(missing_ok=True)  # the folder holds one version whole, whatever came before
        if not newer:
            print("The update that was cut short was undone. The new version waits for \"Update now\".")
            return 1
    else:
        code = _put_to_work(runner, root, replace, before=unfinished["from"], after=before)
        if code == 0:
            unfinished = None
        # Finished: a person's own update goes on to look for a newer version, others leave that to the next check.
        # Not finished: a newer version may be the one that mends it, unless this one just went back.
        if not newer or (code == 0 and unattended) or cut_short() is None and code != 0:
            return code
    try:
        failed = fetched = git("fetch", "--quiet")
        if fetched.returncode == 0:
            target = git("rev-parse", "--verify", "--quiet", "@{upstream}^{commit}")
            failed = target if target.returncode != 0 or not target.stdout.strip() else None
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"KnowItAll2 could not run Git to download the update: {exc}")
        return 1
    if failed is not None:
        detail = _last(failed.stderr) or _last(failed.stdout) or "Git found no version to update to"
        if "authentication" in detail.casefold() or "could not read username" in detail.casefold():
            detail += " (Git could not sign in to the repository; sign in with your usual Git tool, then try again.)"
        print(f"KnowItAll2 could not download the update: {detail}\nNothing was changed.")
        journal.problem("update", f"git fetch failed: {detail}")
        return 1
    after = target.stdout.strip()
    if after == before:
        return 1 if unfinished else _finish_with_new_code(runner, root, unchanged=True)
    try:
        # Only forward: a version that does not follow this one (a rewritten history) is not put in.
        ahead = git("merge-base", "--is-ancestor", before, after)
        if ahead.returncode != 0:
            print(f"KnowItAll2 was not updated: the version offered ({after[:12]}) does not follow the one "
                  f"here ({before[:12]}). Nothing was changed.")
            journal.problem("update", f"the upstream version {after} does not follow {before}")
            return 1
        write_text_atomic(mark, json.dumps({"from": before, "to": after}) + "\n")
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"KnowItAll2 could not put the new version in: {exc}\nNothing was changed.")
        return 1
    if problem := replace(after):
        # A file in use, a full disk: some files may be from each version, so put the old ones back.
        journal.problem("update", f"git reset to {after} failed: {problem}")
        if replace(before) is None:
            _went_back(mark, unfinished)
            print(f"KnowItAll2 could not put the new version in: {problem}\nIt went back to the version you had.")
        else:
            print(f"KnowItAll2 could not put the new version in: {problem}\n" + _finish_hint(root, after))
        return 1
    return _put_to_work(runner, root, replace, before=before, after=after, unfinished=unfinished)


def _put_to_work(runner, root: Path, replace, *, before: str, after: str,
                 unfinished: dict[str, Any] | None = None) -> int:
    """Start the version ``after``, whose files are in the folder, and have it finish the update; when it does not
    start, go back to ``before`` (which ``unfinished`` says still has its own work to finish)."""

    mark = data_home() / UPDATE_MARK   # stays until the new version has finished, or the old one is back
    write_text_atomic(mark, json.dumps({"from": before, "to": after, "whole": True}) + "\n")
    # The new code must at least start before every agent is pointed at it; otherwise go back at once
    # (the folder had no changes of its own, so nothing of the user's is lost).
    try:
        started = runner([sys.executable, "-B", "-P", "-m", "knowitall2", "--version"], capture_output=True,
                         text=True, timeout=120, env=_new_code_environment(root))
        failed = started.returncode != 0
        detail = _last(started.stderr) or _last(started.stdout)
    except (OSError, subprocess.SubprocessError) as exc:
        failed, detail = True, str(exc)
    if failed:
        # Going back is putting a version in too: the mark names it until the folder holds it whole.
        try:
            write_text_atomic(mark, json.dumps({"from": after, "to": before, "back": True}) + "\n")
            undone = replace(before) is None
        except OSError:
            undone = False
        if not undone:
            print(f"KnowItAll2 downloaded a new version that does not start ({detail}), and could not go back "
                  "to the version you had.\n" + _finish_hint(root, before))
            journal.problem("update", f"the new version did not start, and going back to {before} failed: {detail}")
            return 1
        _went_back(mark, unfinished)
        print(f"KnowItAll2 downloaded a new version that does not start ({detail}), so it went back to the "
              "version you had. Nothing else was changed.")
        journal.problem("update", f"the new version did not start, so the update was undone: {detail}")
        return 1
    code = _finish_with_new_code(runner, root, unchanged=False)
    if code == 0:
        mark.unlink(missing_ok=True)
    else:
        print(f"The update did not finish. To go back to the version you had, run: git -C \"{root}\" reset "
              f"--hard {before}")
    return code


def _went_back(mark: Path, unfinished: dict[str, Any] | None) -> None:
    """The folder is back on the version before: what that version had not finished is still to do."""

    if unfinished:
        write_text_atomic(mark, json.dumps({"from": unfinished["from"], "to": unfinished["to"], "whole": True}) + "\n")
    else:
        mark.unlink(missing_ok=True)


def _finish_with_new_code(runner, root: Path, *, unchanged: bool) -> int:
    """Finish with the code now in the folder, not the code of this already-running process."""

    finish = [sys.executable, "-B", "-P", "-m", "knowitall2", "update", "--finish", "--previous", __version__]
    if unchanged:
        finish.append("--unchanged")
    try:
        return runner(finish, env=_new_code_environment(root), timeout=FINISH_LIMIT).returncode
    except subprocess.TimeoutExpired:
        return 1


def _new_code_environment(root: Path) -> dict[str, str]:
    # The new code finishes the update itself: what it runs does not wait for the update it is part of.
    environment = dict(os.environ, **{FINISHING_ENV: "1"})
    environment["PYTHONPATH"] = str(root / "src") + (os.pathsep + environment["PYTHONPATH"]
                                                     if environment.get("PYTHONPATH") else "")
    return environment


def _clear_stale_git_lock(root: Path) -> None:
    """Remove the lock a stopped Git left in the folder, which every later change of its files would stop at."""

    lock = root / ".git" / "index.lock"
    try:
        if time.time() - lock.stat().st_mtime > STALE_GIT_LOCK:
            lock.unlink()
    except OSError:
        pass   # none there, or still in use: Git says so


def finish(*, previous: str, unchanged: bool, codex_running=None) -> int:
    """Refresh every agent and the app after a download, and report in plain words."""

    from .agents import AGENT_NAMES, AgentError, adapter_for, server_launch
    from .agents import instructions
    from .agents.base import install_skill
    from .agents.setup_state import SetupState, setup_note, setup_state
    from .connected import is_connected
    from .agents.codex import hooks_unavailable
    from .app import shortcut
    from .doctor import run_checks
    from .learning.wakeup import reconcile as reconcile_learning_wakeup

    running = codex_running if codex_running is not None else is_codex_running
    # The version last set up on this computer tells what is new, even when the
    # download happened before this ran (the first update from a version without it).
    seen = seen_version()
    if seen is not None and seen != __version__:
        previous, unchanged = seen, False
    elif seen is None and previous == __version__:
        previous, unchanged = None, False
    if unchanged:
        first = f"KnowItAll2 is up to date ({__version__})."
    elif previous is None:
        first = f"KnowItAll2 is now version {__version__}."
    else:
        first = f"KnowItAll2 was updated from {previous} to {__version__}."
    lines = [first]
    todo: list[str] = []
    pending_setup = False
    launch = server_launch()
    shared = is_connected()
    for name in AGENT_NAMES:
        adapter = adapter_for(name)
        state = setup_state(adapter)
        if state == SetupState.PENDING:
            pending_setup = True
        if state != SetupState.CONFIGURED:
            if note := setup_note(adapter, state, shared=shared):
                lines.append(f"- {note.name}: {note.detail}.")
                if note.fix:
                    todo.append(note.fix)
            continue
        # The hook launcher is KnowItAll2's own file and the agent's hook command does not change
        # with it: refresh it even while the agent is open, and with nothing to trust again.
        try:
            refreshed = adapter.refresh_hook_launcher(launch)
        except OSError as exc:
            refreshed = None
            journal.problem("update", f"the {adapter.display_name} hook launcher could not be refreshed: {exc}")
        outdated = [check for check in adapter.checks(launch) if not check.ok]
        # Settings that work but hold something older versions left (Codex's old BEGIN/END lines) are tidied
        # when it is safe to write them; an open Codex can save over its config.toml, so then they wait.
        tidy = not outdated and adapter.tidy_needed() and not (name == "codex" and running())
        if not outdated and not tidy:
            lines.append(f"- {adapter.display_name}: {f'updated ({refreshed})' if refreshed else 'already up to date'}.")
            continue
        # The Skill and the instructions block are KnowItAll2's own text, which agents only read.
        settings_outdated = [check for check in outdated
                             if "Skill" not in check.name and "instructions" not in check.name]
        try:
            if name == "codex" and running():
                # Setup may rewrite Codex's config.toml even when only the Skill is out of
                # date, and an open Codex can overwrite it: refresh only what KnowItAll2 owns.
                changed = install_skill(adapter.skills_dir)
                changed = instructions.install(adapter.instructions_path) or changed
                if settings_outdated:
                    lines.append(f"- Codex: {'its KnowItAll2 instructions were updated; ' if changed else ''}"
                                 "its settings need a change that cannot be made while Codex is open.")
                    todo.append(f"Close Codex, then run the update again (in another agent, or in a terminal: "
                                f"{update_command()}).")
                else:
                    lines.append("- Codex: its KnowItAll2 instructions were updated.")
                continue
            changes = [*([refreshed] if refreshed else []), *adapter.setup(launch)]
        except (AgentError, OSError) as exc:
            lines.append(f"- {adapter.display_name}: could not be updated: {exc}")
            continue
        lines.append(f"- {adapter.display_name}: updated ({'; '.join(changes) if changes else 'nothing to change'}).")
        # Where no Windows command can run the hooks, setup left them out and its change says why: nothing to trust.
        if (name == "codex" and any("hook" in check.name.lower() for check in settings_outdated)
                and not hooks_unavailable(launch)):
            todo.append(TRUST_HOOKS)
        if name == "claude-code" and settings_outdated:
            todo.append("Quit and reopen Claude Code so it keeps the new settings.")
    try:
        for change in shortcut.install():
            lines.append(f"- The app: {change}.")
        write_launcher()
        from .app import ensure_running

        if started := ensure_running():
            lines.append(f"- The app: {started}.")
    except Exception as exc:
        lines.append(f"- The app's shortcut could not be refreshed: {exc}")
    try:
        if wakeup := reconcile_learning_wakeup():
            lines.append(f"- {wakeup}")
    except Exception as exc:
        lines.append(f"- The Windows learning wakeup could not be refreshed: {exc}")
    if not unchanged:
        try:
            from .learning.command import adopt_current_model

            moved = adopt_current_model()
        except Exception as exc:
            moved = None
            journal.problem("update", f"the learning model could not be updated: {exc}")
        if moved:
            lines.append(f"- Learning: now uses {moved}, which learns more, and more accurately. You can choose "
                         "another model in the app, under Learning.")
        try:
            from .learning.command import adopt_current_daily_limit

            limit = adopt_current_daily_limit()
        except Exception as exc:
            limit = None
            journal.problem("update", f"the learning limit could not be updated: {exc}")
        if limit:
            lines.append(f"- Learning: finished chats may now use up to {limit} calls a day, so they are reviewed "
                         "sooner; calls are made only for chats that wait. You can change it in the app, under "
                         "Learning.")
        try:
            from .learning import catchup
            from .paths import database_path
            from .store import Store

            store = Store.open(database_path())
            try:
                repaired = catchup.repair_once(store)
            finally:
                store.close()
        except Exception as exc:
            repaired = 0
            from .learning.state import LockBusy

            if not isinstance(exc, LockBusy):  # a learning run holds the lock: checked at the next update
                journal.problem("update", f"skipped past sessions could not be checked: {exc}")
        if repaired:
            lines.append(f"- Learning: {repaired} past sessions that were never learned are listed again under "
                         "catching up.")
    failing = [check for check in run_checks() if not check.ok]
    if failing:
        lines.append("Health check: " + "; ".join(f"{check.name}: {check.detail}" for check in failing))
    elif pending_setup:
        lines.append("Health check: checks passed with setup pending.")
    else:
        lines.append("Health check: everything is working.")
    if not unchanged:
        notes = changelog_since(previous)
        if notes:
            lines.append("What's new:")
            lines.extend(f"  {note}" for note in notes)
        todo.append(open_chats_advice(previous))
    if todo:
        lines.append("What to do now:")
        lines.extend(f"  {number}. {item}" for number, item in enumerate(todo, 1))
    print("\n".join(lines))
    remember_version()
    if not unchanged:
        journal.record_standalone("settings", first.removesuffix("."), outcome="updated", agent="update")
    return 0


def seen_version() -> str | None:
    try:
        return read_text(data_home() / VERSION_FILE).strip() or None
    except OSError:
        return None


def remember_version() -> None:
    """Note the version set up on this computer, for the next update's "what's new"."""

    try:
        write_text_atomic(data_home() / VERSION_FILE, __version__ + "\n")
    except OSError:
        pass


def changelog_since(previous: str | None, *, limit: int = 12) -> list[str]:
    """The headline of each change in the versions after ``previous`` (None: this version only)."""

    root = checkout_root() or Path(__file__).resolve().parents[2]
    try:
        text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    except OSError:
        return []
    notes: list[str] = []
    # Only dated (released) sections; a checkout between releases has an undated "## Unreleased" section too.
    for match in re.finditer(r"^## (\S+) \(.*?\)\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL):
        if previous is None and match.group(1) != __version__:
            continue
        if previous is not None and _version_key(match.group(1)) <= _version_key(previous):
            continue
        # A heading may wrap onto the next line (0.11.0's "... are told apart." did, and was left out).
        for bold in re.findall(r"^- \*\*(.+?)\*\*", match.group(2), re.MULTILINE | re.DOTALL):
            notes.append(f"{match.group(1)}: {' '.join(bold.split()).rstrip('.')}")
    return notes[:limit]


def is_codex_running() -> bool:
    """Whether a Codex app or command-line session is open on this computer."""

    try:
        if sys.platform == "win32":
            listed = subprocess.run(["tasklist", "/FI", "IMAGENAME eq codex.exe", "/NH"], capture_output=True,
                                    text=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
            return "codex.exe" in listed.stdout.casefold()
        return subprocess.run(["pgrep", "-x", "codex"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return True  # When unsure, assume it is open and leave its settings alone.


# The first version whose MCP server is the front, which runs the installed code for every request.
FRONT_SINCE = "0.4.0"


def open_chats_advice(previous: str | None) -> str:
    """What an update means for chats that are already open."""

    if previous is None or _version_key(previous) < _version_key(FRONT_SINCE):
        return ("Quit and reopen Claude Code and Codex once, so chats that are open now use the new version. "
                "After that, updates reach open chats by themselves.")
    return ("Chats that are open use the new version from their next KnowItAll2 request; new KnowItAll2 tools "
            "appear in open Codex chats after Codex restarts.")


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) if part.isdigit() else 0 for part in version.split("."))


def _finish_hint(root: Path, target: str) -> str:
    return f"To finish putting it in, run: git -C \"{root}\" reset --hard {target}\nThen run the update again."


def _dirty_message(root: Path, porcelain: str) -> str:
    """Why the update stops at a folder with changes, and the exact command that gets it going again."""

    files = [line[3:].strip() for line in porcelain.splitlines() if line.strip()]
    shown = ", ".join(files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")
    return (f"KnowItAll2 was not updated: its folder {root} has local changes ({shown}). Nothing was changed.\n"
            f"If you did not change these files yourself, put them back with: git -C \"{root}\" reset --hard HEAD\n"
            "Then run the update again.")


def _last(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1][:300] if lines else ""
