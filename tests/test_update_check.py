"""Updates that come by themselves (0.15.0): the check, when an update starts, and requests from the server.

Real Git, with the installed clone in the data home made from a local "release repository".
"""

import json
import os
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import _support  # noqa: F401

from knowitall2 import __version__, update, update_check
from knowitall2.app import api

NEWER = "99.0.0"
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


class Launcher:
    """Stands in for ``subprocess.Popen``: records what would have started in the background."""

    def __init__(self) -> None:
        self.started: list[list[str]] = []

    def __call__(self, command, **options):
        self.started.append(command)
        return mock.Mock()


class UpdateCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.home = root / "home"
        self.origin = root / "release"
        self.clone = self.home / "app"
        self.git(root, "init", "--quiet", "-b", "main", str(self.origin))
        self.write_version(__version__)
        self.commit(self.origin, "this version")
        self.git(root, "clone", "--quiet", str(self.origin), str(self.clone))
        environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        # The code under test runs from the installed clone in the data home.
        root_patch = mock.patch.object(update, "checkout_root", return_value=self.clone)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        self.launcher = Launcher()

    def git(self, folder: Path, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.com",
                               *arguments], capture_output=True, text=True, check=True).stdout.strip()

    def commit(self, folder: Path, message: str) -> str:
        self.git(folder, "add", "-A")
        self.git(folder, "commit", "--quiet", "-m", message)
        return self.git(folder, "rev-parse", "HEAD")

    def write_version(self, version: str) -> None:
        package = self.origin / "src" / "knowitall2"
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")

    def release(self, version: str = NEWER) -> str:
        self.write_version(version)
        return self.commit(self.origin, f"release {version}")

    def maybe(self, **options):
        options.setdefault("codex_running", lambda: False)
        options.setdefault("learning", lambda: False)
        options.setdefault("launcher", self.launcher)
        return update_check.maybe_update(now=options.pop("now", NOW), **options)

    def state(self) -> dict:
        return json.loads((self.home / update_check.STATE_FILE).read_text(encoding="utf-8"))

    # The check

    def test_a_newer_release_is_found_without_changing_the_folder(self) -> None:
        before = self.git(self.clone, "rev-parse", "HEAD")
        commit = self.release()
        found = update_check.check(now=NOW)
        self.assertEqual((found["available"], found["commit"], found["reason"]), (NEWER, commit, None))
        self.assertEqual(before, self.git(self.clone, "rev-parse", "HEAD"))
        self.assertEqual("", self.git(self.clone, "status", "--porcelain"))
        self.assertEqual(NEWER, update_check.status()["available"])

    def test_the_release_repository_is_asked_at_most_every_six_hours(self) -> None:
        update_check.check(now=NOW)
        self.release()
        calls: list = []

        def runner(command, **options):
            calls.append(command)
            return subprocess.run(command, **options)

        self.assertIsNone(update_check.check(now=NOW + timedelta(hours=5), runner=runner)["available"])
        self.assertEqual([], calls)
        self.assertEqual(NEWER, update_check.check(now=NOW + timedelta(hours=7), runner=runner)["available"])
        self.assertTrue(calls)

    def test_nothing_newer_and_a_history_that_moved_are_not_offered(self) -> None:
        self.assertIsNone(update_check.check(now=NOW)["available"])
        (self.clone / "local.txt").write_text("mine\n", encoding="utf-8")
        self.commit(self.clone, "a change made here")
        self.release()
        found = update_check.check(force=True, now=NOW)
        self.assertIsNone(found["available"])
        self.assertIn("does not follow", found["reason"])

    def test_an_unreachable_repository_is_said_and_nothing_starts(self) -> None:
        self.git(self.clone, "remote", "set-url", "origin", str(self.origin) + "-gone")
        found = update_check.check(now=NOW)
        self.assertIsNone(found["available"])
        self.assertIn("could not be reached", found["reason"])
        self.assertIsNone(self.maybe())
        self.assertEqual([], self.launcher.started)

    def test_a_copy_that_is_not_the_installed_one_never_updates_itself(self) -> None:
        self.release()
        with mock.patch.object(update, "checkout_root", return_value=Path(self.temporary.name) / "release"):
            self.assertIsNone(update_check.installed_root())
            self.assertFalse(update_check.status()["installed"])
            self.assertIsNone(self.maybe())
            self.assertIn("not the installed one", update_check.check(force=True, now=NOW)["reason"])
        self.assertEqual([], self.launcher.started)

    def test_a_clone_elsewhere_never_updates_itself_even_when_the_update_script_runs_it(self) -> None:
        # The fresh review (2026-12-06, item 5): a developer who ran setup from their own checkout would have had it
        # moved forward by itself.
        elsewhere = Path(self.temporary.name) / "dev" / "knowitall2"
        with mock.patch.object(update, "checkout_root", return_value=elsewhere):
            update.launcher_path().parent.mkdir(parents=True, exist_ok=True)
            update.launcher_path().write_text(f"sys.path.insert(0, {str(elsewhere / 'src')!r})\n", encoding="utf-8")
            self.assertIsNone(update_check.installed_root())

    # When an update starts

    def test_a_new_version_goes_in_by_itself_in_the_background(self) -> None:
        self.release()
        now = datetime.now(timezone.utc)   # "still starting" is judged by the real clock
        self.assertEqual("automatic", self.maybe(now=now))
        [command] = self.launcher.started
        self.assertEqual(command[-4:], ["update", "--background", "--why", "automatic"])
        self.assertEqual("automatic", self.state()["running"]["why"])
        self.assertTrue(update_check.status()["running"])
        # Started once: the next check sees it running.
        self.assertIsNone(self.maybe(now=now))
        self.assertEqual(1, len(self.launcher.started))

    def test_with_updates_set_to_ask_a_new_version_waits_for_the_user(self) -> None:
        update_check.set_automatic(False)
        self.release()
        self.assertIsNone(self.maybe())
        self.assertEqual([], self.launcher.started)
        status = update_check.status()
        self.assertEqual((status["available"], status["automatic"]), (NEWER, False))
        self.assertEqual("asked", update_check.maybe_update(asked=True, now=NOW, launcher=self.launcher,
                                                            codex_running=lambda: True, learning=lambda: False))
        self.assertEqual(self.launcher.started[0][-1], "asked")

    def test_an_automatic_update_waits_a_day_for_codex_to_close(self) -> None:
        self.release()
        self.assertIsNone(self.maybe(codex_running=lambda: True))
        self.assertTrue(update_check.status()["waiting_for_codex"])
        self.assertIsNone(self.maybe(codex_running=lambda: True, now=NOW + timedelta(hours=23)))
        self.assertEqual([], self.launcher.started)
        self.assertEqual("automatic", self.maybe(codex_running=lambda: True, now=NOW + timedelta(hours=25)))

    def test_no_update_starts_while_learning_runs_and_a_request_waits_for_it(self) -> None:
        self.release()
        update_check.note_request({"ok": True, "update": {"request": "upd-1", "at": "2026-12-06T11:00:00Z"}})
        self.assertIsNone(self.maybe(learning=lambda: True))
        self.assertEqual([], self.launcher.started)
        self.assertIsNotNone(update_check.status()["requested"])
        self.assertEqual("server", self.maybe())
        self.assertIsNone(update_check.status()["requested"])

    def test_no_second_update_starts_while_one_holds_the_update_lock(self) -> None:
        from knowitall2.learning.state import RunLock

        self.release()
        with RunLock(self.home / update.UPDATE_LOCK):
            self.assertIsNone(self.maybe())
        self.assertEqual([], self.launcher.started)

    def test_a_version_that_could_not_be_put_in_is_tried_by_itself_once_a_day(self) -> None:
        # The fresh review (2026-12-06, item 1): a failed update was started again at every check, every few minutes.
        commit = self.release()
        failed = {"at": "2026-12-06T12:00:00Z", "commit": commit}   # noted when it started, whatever came of it
        (self.home / update_check.STATE_FILE).write_text(json.dumps({"attempt": failed}), encoding="utf-8")
        self.assertIsNone(self.maybe(now=NOW + timedelta(minutes=5)))
        self.assertIsNone(self.maybe(now=NOW + timedelta(hours=23)))
        self.assertEqual([], self.launcher.started)
        self.assertEqual("automatic", self.maybe(now=NOW + timedelta(hours=25)))

    def test_a_newer_release_or_the_users_request_does_not_wait_for_the_failed_ones_day(self) -> None:
        commit = self.release()
        failed = {"at": "2026-12-06T12:00:00Z", "commit": commit}   # noted when it started, whatever came of it
        (self.home / update_check.STATE_FILE).write_text(json.dumps({"attempt": failed}), encoding="utf-8")
        self.assertEqual("asked", update_check.maybe_update(asked=True, now=NOW + timedelta(minutes=5),
                                                            launcher=self.launcher, codex_running=lambda: False,
                                                            learning=lambda: False))
        (self.home / update_check.STATE_FILE).write_text(json.dumps({"attempt": failed}), encoding="utf-8")
        self.release("99.0.1")
        update_check.check(force=True, now=NOW + timedelta(minutes=6))
        self.assertEqual("automatic", self.maybe(now=NOW + timedelta(minutes=7)))

    def test_an_update_that_died_before_it_could_say_so_is_not_started_at_every_check(self) -> None:
        # The second review (2026-12-06, item 1): only a finished update wrote what came of it.
        self.release()
        self.assertEqual("automatic", self.maybe())
        state = self.state()
        state.pop("running")   # the background update died before it took the update lock
        (self.home / update_check.STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
        self.assertIsNone(self.maybe(now=NOW + timedelta(minutes=10)))
        self.assertEqual(1, len(self.launcher.started))
        self.assertEqual("automatic", self.maybe(now=NOW + timedelta(hours=25)))

    def test_a_request_the_check_could_not_answer_waits_for_the_next_check(self) -> None:
        # The second review (C): a fetch that failed answered the request, so it was lost.
        update_check.note_request({"update": {"request": "upd-3"}})
        self.git(self.clone, "remote", "set-url", "origin", str(self.origin) + "-gone")
        self.assertIsNone(self.maybe())
        self.assertIsNotNone(update_check.status()["requested"])
        self.git(self.clone, "remote", "set-url", "origin", str(self.origin))
        self.release()
        self.assertEqual("server", self.maybe(now=NOW + timedelta(minutes=11)))

    def test_a_request_whose_update_could_not_be_started_waits_for_the_next_check(self) -> None:
        # The second review (D).
        self.release()
        update_check.note_request({"update": {"request": "upd-4"}})

        def launcher(command, **options):
            raise FileNotFoundError("no python")

        self.assertIsNone(self.maybe(launcher=launcher))
        self.assertNotIn("running", self.state())
        self.assertEqual("upd-4", self.state()["request"]["id"])
        self.assertNotIn("upd-4", self.state().get("acted", []))

    def test_a_log_open_failure_keeps_the_update_request(self) -> None:
        self.release()
        update_check.note_request({"update": {"request": "upd-c"}})
        log_path = self.home / update_check.LOG_FILE
        log_path.mkdir()
        self.assertIsNone(self.maybe())
        self.assertEqual("upd-c", self.state()["request"]["id"])
        self.assertNotIn("running", self.state())
        log_path.rmdir()
        self.assertEqual("server", self.maybe())

    def test_learning_steps_aside_for_an_update_that_was_just_started_or_holds_the_lock(self) -> None:
        # The second review (B): each side takes its own lock and then looks at the other's.
        from knowitall2.learning.state import RunLock

        self.assertFalse(update_check.in_progress())
        with RunLock(self.home / update.UPDATE_LOCK):
            self.assertTrue(update_check.in_progress())
        self.release()
        self.assertEqual("automatic", self.maybe(now=datetime.now(timezone.utc)))
        self.assertTrue(update_check.in_progress())   # started, and not yet holding the update lock

    def test_the_report_says_which_of_the_servers_requests_were_taken_up(self) -> None:
        update_check.note_request({"update": {"request": "upd-5"}})
        self.assertIsNone(self.maybe())   # nothing newer: answered
        self.assertEqual(["upd-5"], update_check.status()["acted"])
        update_check.maybe_update(asked=True, now=NOW, launcher=self.launcher)
        self.assertEqual(["upd-5"], update_check.status()["acted"])   # the app's own requests are not the server's

    def test_a_request_is_answered_only_by_a_check_made_after_it_arrived(self) -> None:
        # The third review (item 1): a routine check from before the request answered it.
        self.assertIsNone(update_check.check(now=NOW)["available"])   # 12:00: nothing new
        self.release()                                                 # a release lands
        update_check.note_request({"update": {"request": "upd-8"}})   # the admin asks
        self.assertEqual("server", self.maybe(now=NOW + timedelta(minutes=3)))

    def test_a_request_meeting_a_lasting_problem_is_answered(self) -> None:
        # The third review (item 3): it waited for ever, fetching every ten minutes.
        (self.clone / "local.txt").write_text("mine\n", encoding="utf-8")
        self.commit(self.clone, "a change made here")
        self.release()
        update_check.note_request({"update": {"request": "upd-9"}})
        self.assertIsNone(self.maybe())
        self.assertIn("upd-9", self.state()["acted"])
        self.assertEqual([], self.launcher.started)

    def test_a_request_not_acted_on_for_a_week_is_dropped(self) -> None:
        update_check.set_automatic(False)
        old = {"id": "upd-10", "at": "2026-11-20T00:00:00Z", "noted_at": "2026-11-20T00:00:00Z"}
        (self.home / update_check.STATE_FILE).write_text(json.dumps({"request": old}), encoding="utf-8")
        self.release()
        self.assertIsNone(self.maybe())
        self.assertIn("upd-10", self.state()["acted"])
        self.assertEqual([], self.launcher.started)

    def test_every_learning_task_steps_aside_for_an_update_except_the_updates_own(self) -> None:
        # The third review (item 2): catch-up and the other learner-lock work did not wait for an update.
        from knowitall2.learning.state import LockBusy, RunLock, UpdateInProgress, learner_lock

        with RunLock(self.home / update.UPDATE_LOCK):
            with self.assertRaises(UpdateInProgress), learner_lock():
                pass
            self.assertTrue(issubclass(UpdateInProgress, LockBusy))   # callers already wait on a busy lock
            with mock.patch.dict(os.environ, {"KNOWITALL2_UPDATING": "1"}), learner_lock():
                pass   # the update's own finishing step runs its catch-up repair

    def test_an_update_and_a_conversation_history_pass_wait_for_each_other(self) -> None:
        from knowitall2 import conversation_settings, conversation_work
        from knowitall2.conversation_store import folder
        from knowitall2.learning.state import RunLock

        self.release()
        with RunLock(folder() / conversation_work.LOCK_NAME):
            self.assertIsNone(self.maybe(learning=None))
        self.assertEqual([], self.launcher.started)
        with mock.patch.object(conversation_settings, "active", return_value=True), \
                mock.patch.object(conversation_work, "_pass", return_value="passed") as passed:
            with RunLock(self.home / update.UPDATE_LOCK):
                self.assertIsNone(conversation_work.run())
            passed.assert_not_called()
            self.assertEqual("passed", conversation_work.run())
        self.assertEqual("automatic", self.maybe(learning=None))

    def test_a_state_lock_that_stays_taken_puts_the_request_back(self) -> None:
        # The third review (item 5).
        request = {"id": "upd-11", "at": "2026-12-06T11:00:00Z"}
        state = {"acted": ["upd-11"], "running": {"why": "server", "request": request}}
        (self.home / update_check.STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
        real = update_check._change_state
        calls = []

        def flaky(change):
            calls.append(change)
            if len(calls) == 1:
                raise OSError("the update state stayed locked")
            return real(change)

        with mock.patch.object(update_check, "_change_state", side_effect=flaky), \
                mock.patch.object(update, "_run") as run:
            self.assertEqual(1, update_check.run_background("server"))
        run.assert_not_called()
        after = self.state()
        self.assertNotIn("running", after)
        self.assertEqual((after["request"]["id"], after["acted"]), ("upd-11", []))

    def test_only_one_process_decides_at_a_time(self) -> None:
        from knowitall2.learning.state import RunLock

        self.release()
        with RunLock(self.home / update_check.DECIDE_LOCK):
            self.assertIsNone(self.maybe())
        self.assertEqual([], self.launcher.started)

    def test_the_update_runs_with_the_python_knowitall2_was_set_up_with(self) -> None:
        python = Path(self.temporary.name) / "setup-python" / ("python.exe" if os.name == "nt" else "python3")
        python.parent.mkdir()
        python.write_text("", encoding="utf-8")
        update.launcher_path().parent.mkdir(parents=True, exist_ok=True)
        update.launcher_path().write_text(f"import os\nSETUP_PYTHON = {str(python)!r}\n", encoding="utf-8")
        self.assertEqual(str(python), update_check._update_python())
        self.release()
        self.assertEqual("automatic", self.maybe())
        self.assertEqual(str(python), self.launcher.started[0][0])

    def test_where_a_job_does_not_allow_leaving_it_the_update_starts_inside_it(self) -> None:
        self.release()
        calls = []

        def launcher(command, **options):
            calls.append(options.get("creationflags"))
            if len(calls) == 1:
                raise PermissionError("access denied")
            return mock.Mock()

        self.assertEqual("automatic", self.maybe(launcher=launcher))
        self.assertEqual(2, len(calls))

    def test_learning_does_not_start_while_an_update_puts_a_version_in(self) -> None:
        from knowitall2 import hooks
        from knowitall2.learning.state import LearnerSettings, RunLock, save_settings

        save_settings(LearnerSettings(enabled=True))
        started = []
        with RunLock(self.home / update.UPDATE_LOCK):
            self.assertFalse(hooks.maybe_start_learner(force=True, launcher=lambda *a, **k: started.append(a)))
        self.assertEqual([], started)

    # Requests from the server's dashboard

    def test_the_servers_request_is_acted_on_once(self) -> None:
        self.release()
        answer = {"ok": True, "update": {"request": "upd-1", "at": "2026-12-06T11:00:00Z", "by": "keeper"}}
        update_check.note_request(answer)
        self.assertEqual("server", self.maybe())
        self.assertEqual(["upd-1"], self.state()["acted"])
        update_check.note_request(answer)   # the server keeps answering with it until it is a week old
        self.assertIsNone(self.state().get("request"))
        (self.home / update_check.STATE_FILE).write_text(json.dumps({"acted": "upd-1"}), encoding="utf-8")
        update_check.set_automatic(False)
        self.assertIsNone(self.maybe())
        self.assertEqual(1, len(self.launcher.started))

    def test_dashboard_request_respects_ask_me_first_and_cannot_replace_local_approval(self) -> None:
        update_check.set_automatic(False)
        self.release()
        update_check.note_request({"update": {"request": "upd-a"}})
        self.assertIsNone(self.maybe())
        self.assertEqual([], self.launcher.started)
        status = update_check.status()
        self.assertEqual(status["available"], NEWER)
        self.assertTrue(status["confirm_locally"])

        self.assertIsNone(update_check.maybe_update(asked=True, now=NOW, launcher=self.launcher,
                                                   learning=lambda: True))
        # Another dashboard request cannot replace the local approval waiting for learning.
        update_check.note_request({"update": {"request": "upd-b"}})
        self.assertFalse(update_check.status()["confirm_locally"])
        self.assertEqual("asked", self.maybe())
        self.assertEqual(["upd-a"], update_check.status()["acted"])
        self.assertEqual(1, len(self.launcher.started))

    def test_a_request_with_nothing_newer_is_answered_without_an_update(self) -> None:
        update_check.note_request({"update": {"request": "upd-2"}})
        self.assertIsNone(self.maybe())
        self.assertEqual(["upd-2"], self.state()["acted"])
        self.assertEqual([], self.launcher.started)

    def test_the_users_own_request_does_not_make_the_servers_one_new_again(self) -> None:
        # The fresh review (2026-12-06, item 6): one remembered id let the server's request, still sent for a week,
        # be acted on again after the user's own "Update now".
        self.release()
        answer = {"update": {"request": "upd-1"}}
        update_check.note_request(answer)
        self.assertEqual("server", self.maybe())
        (self.home / update.UPDATE_LOCK).unlink(missing_ok=True)
        state = self.state()
        state.pop("running", None)   # the first update finished
        (self.home / update_check.STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual("asked", update_check.maybe_update(asked=True, now=NOW + timedelta(minutes=1),
                                                            launcher=self.launcher, codex_running=lambda: False,
                                                            learning=lambda: False))
        update_check.note_request(answer)
        self.assertIsNone(update_check.status()["requested"])
        self.assertEqual(2, len(self.launcher.started))

    def test_answers_without_a_request_or_with_a_strange_one_change_nothing(self) -> None:
        for answer in (None, "x", {"ok": True}, {"update": "now"}, {"update": {"request": 5}},
                       {"update": {"request": "local-supplied"}}):
            update_check.note_request(answer)
        self.assertFalse((self.home / update_check.STATE_FILE).exists())

    # The background update

    def test_on_windows_the_update_runs_with_the_console_python_not_the_windowless_one(self) -> None:
        folder = Path(self.temporary.name) / "python"
        folder.mkdir()
        for name in ("python.exe", "pythonw.exe"):
            (folder / name).write_text("", encoding="utf-8")
        with mock.patch.object(update_check.sys, "platform", "win32"), \
                mock.patch.object(update_check.sys, "executable", str(folder / "pythonw.exe")):
            self.assertEqual(str(folder / "python.exe"), update_check._console_python())
        with mock.patch.object(update_check.sys, "platform", "linux"), \
                mock.patch.object(update_check.sys, "executable", "/usr/bin/python3"):
            self.assertEqual("/usr/bin/python3", update_check._console_python())

    def test_the_background_update_keeps_what_came_of_it(self) -> None:
        (self.home / update_check.LOG_FILE).write_text(
            f"KnowItAll2 was updated from {__version__} to {NEWER}.\n- Codex: updated.\n", encoding="utf-8")
        (self.home / update_check.STATE_FILE).write_text(json.dumps({"running": {"commit": "abc", "why": "server"}}),
                                                         encoding="utf-8")
        with mock.patch.object(update, "_run", return_value=0), mock.patch.object(update, "seen_version",
                                                                                  return_value=NEWER):
            self.assertEqual(0, update_check.run_background("server"))
        last = self.state()["last"]
        self.assertEqual((last["ok"], last["from"], last["to"], last["why"], last["commit"]),
                         (True, __version__, NEWER, "server", "abc"))
        self.assertEqual(last["detail"], f"KnowItAll2 was updated from {__version__} to {NEWER}.")
        self.assertNotIn("running", self.state())

    def test_a_background_update_that_fails_says_why(self) -> None:
        (self.home / update_check.LOG_FILE).write_text("KnowItAll2 could not download the update: offline\n",
                                                       encoding="utf-8")
        with mock.patch.object(update, "_run", return_value=1), mock.patch.object(update, "seen_version",
                                                                                  return_value=__version__):
            self.assertEqual(1, update_check.run_background("nonsense"))
        last = self.state()["last"]
        self.assertEqual((last["ok"], last["why"]), (False, "automatic"))
        self.assertIn("offline", last["detail"])

    def test_a_second_background_update_leaves_the_first_ones_work_alone(self) -> None:
        # The fresh review (2026-12-06, item 2): a second launch recorded a failure while the first still ran.
        from knowitall2.learning.state import RunLock

        running = {"running": {"why": "automatic", "started_at": "2026-12-06T12:00:00Z"}}
        (self.home / update_check.STATE_FILE).write_text(json.dumps(running), encoding="utf-8")
        with RunLock(self.home / update.UPDATE_LOCK), mock.patch.object(update, "_run") as run, \
                mock.patch.object(update, "LOCK_WAIT", 0.05):
            self.assertEqual(0, update_check.run_background("automatic"))
        run.assert_not_called()
        self.assertEqual(running, self.state())

    def test_a_look_at_the_update_lock_does_not_make_the_update_give_up(self) -> None:
        # Release review 2026-12-24, item 4: looking takes the lock for a moment, and the update left it at that.
        from knowitall2.learning.state import RunLock

        looking = RunLock(self.home / update.UPDATE_LOCK)
        looking.__enter__()
        timer = threading.Timer(0.3, looking.__exit__)
        timer.start()
        self.addCleanup(timer.join)
        with mock.patch.object(update, "_run", return_value=0) as run:
            self.assertEqual(0, update_check.run_background("automatic"))
        run.assert_called_once()

    def cut_short(self, commit: str) -> None:
        self.git(self.clone, "fetch", "--quiet")
        before = self.git(self.clone, "rev-parse", "HEAD")
        self.git(self.clone, "reset", "--hard", "--quiet", commit)
        (self.home / update.UPDATE_MARK).write_text(json.dumps({"from": before, "to": commit}), encoding="utf-8")

    def test_an_update_that_was_cut_short_is_finished_by_itself(self) -> None:
        # Item 3: the folder was up to date, so no later check started anything.
        self.cut_short(self.release())
        self.git(self.clone, "remote", "set-url", "origin", str(self.origin) + "-gone")
        self.assertEqual("automatic", self.maybe(codex_running=lambda: True))
        self.assertTrue(update_check.status()["cut_short"])
        self.assertEqual(NEWER, update_check.status()["available"])
        state = self.state()
        state.pop("running")
        (self.home / update_check.STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
        self.assertIsNone(self.maybe(now=NOW + timedelta(minutes=50)))
        self.assertEqual("automatic", self.maybe(now=NOW + timedelta(minutes=61)))
        (self.home / update.UPDATE_MARK).unlink()   # finished: not offered again
        self.git(self.clone, "remote", "set-url", "origin", str(self.origin))
        self.assertIsNone(self.maybe(now=NOW + timedelta(hours=3)))
        self.assertIsNone(update_check.status()["available"])

    def test_with_updates_set_to_ask_a_cut_short_one_is_finished_and_nothing_newer_put_in(self) -> None:
        update_check.set_automatic(False)
        self.cut_short(self.release())
        update_check.note_request({"update": {"request": "upd-20"}})
        self.assertEqual("automatic", self.maybe())
        self.assertIsNotNone(update_check.status()["requested"])   # still waits for the user
        for allowed, why in ((False, "automatic"), (True, "asked")):
            with mock.patch.object(update, "_run", return_value=0) as run:
                update_check.run_background(why)
            self.assertEqual({"unattended": True, "newer": allowed}, run.call_args.kwargs)

    def test_a_choice_that_cannot_be_read_counts_as_ask(self) -> None:
        # Item 5: a damaged settings file turned automatic updates on again.
        self.assertTrue(update_check.automatic())
        for damaged in ("\0" * 24, "", "[]"):
            (self.home / update_check.SETTINGS_FILE).write_text(damaged, encoding="utf-8")
            self.assertFalse(update_check.automatic(), damaged)
        update_check.set_automatic(True)
        self.assertTrue(update_check.automatic())

    def test_a_learning_run_that_started_meanwhile_keeps_the_request_for_after_it(self) -> None:
        # The fresh review (2026-12-06, item 3): learning could start between the decision and the update.
        request = {"id": "upd-7", "at": "2026-12-06T11:00:00Z", "by": "keeper"}
        state = {"acted": ["upd-7"], "running": {"why": "server", "request": request}}
        (self.home / update_check.STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
        with mock.patch.object(update_check, "_learning_busy", return_value=True), \
                mock.patch.object(update, "_run") as run:
            self.assertEqual(0, update_check.run_background("server"))
        run.assert_not_called()
        after = self.state()
        self.assertNotIn("running", after)
        self.assertEqual((after["request"], after["acted"]), (request, []))


class UpdateHealthTests(unittest.TestCase):
    """What the app's "Needs you" says about updates."""

    def health(self, **update) -> dict:
        found = {"level": "ok", "headline": "Everything is working", "items": []}
        status = {"installed": True, "available": None, "running": None, "last": None,
                  "requested": None, "automatic": True,
                  "waiting_for_codex": False, **update}
        api._add_update_health(found, status)
        return found

    def test_each_state_is_said_once(self) -> None:
        self.assertEqual([], self.health()["items"])
        self.assertEqual([], self.health(available=NEWER)["items"])   # goes in by itself: nothing needs the user
        [item] = self.health(available=NEWER, automatic=False)["items"]
        self.assertEqual(item["action"], {"label": "Update now", "update": "now"})
        [item] = self.health(available=NEWER, waiting_for_codex=True)["items"]
        self.assertIn("when Codex is closed", item["text"])
        [item] = self.health(running={"why": "automatic"})["items"]
        self.assertIn("putting in a new version now", item["text"])
        failed = self.health(available=NEWER, last={"ok": False, "detail": "offline"})
        self.assertEqual((failed["level"], failed["items"][0]["action"]["label"]), ("problem", "Try again"))
        self.assertEqual("Something needs fixing", failed["headline"])
        [item] = self.health(available=NEWER, cut_short=True, last={"ok": False, "detail": "offline"})["items"]
        self.assertIn("was cut short", item["text"])

    def test_the_app_route_sets_the_choice_and_asks(self) -> None:
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"KNOWITALL2_HOME": home}):
            answer = api.update({}, {"automatic": False}, None)
            self.assertFalse(answer["update"]["automatic"])
            self.assertIsNone(answer["started"])
            with self.assertRaises(api.MemoryInputError):
                api.update({}, {"automatic": "yes"}, None)
            with mock.patch.object(update_check, "write_text_atomic", side_effect=OSError("disk full")), \
                    self.assertRaisesRegex(api.MemoryInputError, "could not be saved"):
                api.update({}, {"automatic": True}, None)
            with mock.patch.object(update_check, "maybe_update", return_value="asked") as started:
                self.assertEqual("asked", api.update({}, {"now": True}, None)["started"])
            started.assert_called_once_with(asked=True)


if __name__ == "__main__":
    unittest.main()
