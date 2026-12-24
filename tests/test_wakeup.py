from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from xml.etree import ElementTree as ET

from knowitall2.learning import wakeup


class WindowsWakeupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.python = self.home / "python.exe"
        self.pythonw = self.home / "pythonw.exe"
        self.pythonw.touch()
        self.sid = "S-1-5-21-1-2-3-1001"
        self.account = "DESKTOP\\Example"
        for name, value in (("_installed_home", self.home), ("_active", True),
                            ("console_python", str(self.python)), ("_identity", (self.sid, self.account))):
            patch = mock.patch.object(wakeup, name, return_value=value)
            setattr(self, name, patch.start())
            self.addCleanup(patch.stop)
        self.peer = mock.patch.object(wakeup, "_powershell")
        self.scheduler = self.peer.start()
        self.addCleanup(self.peer.stop)

    def definition(self):
        return wakeup._xml(self.home, self.pythonw, self.sid, start=datetime.now(timezone.utc))

    def test_install_registers_one_interactive_profile_task_and_update_reuses_it(self):
        self.scheduler.side_effect = ["", "", self.definition()]
        self.assertIn("set up", wakeup.reconcile())
        self.assertIn("Register-ScheduledTask", self.scheduler.call_args.args[0])
        self.assertNotIn(" -Force", self.scheduler.call_args.args[0])
        self.assertTrue((self.home / wakeup._SCRIPT).is_file())
        task = ET.fromstring(self.definition())
        self.assertTrue(wakeup._matches(task, self.home, self.pythonw, self.sid, self.account))
        self.assertEqual("PT10M", wakeup._field(task, "Triggers/TimeTrigger/Repetition/Interval"))
        self.assertIsNone(wakeup.reconcile())
        self.assertEqual(3, self.scheduler.call_count)

    def test_exported_account_name_and_omitted_default_run_level_are_equivalent(self):
        definition = self.definition().replace(f"<LogonTrigger><UserId>{self.sid}", f"<LogonTrigger><UserId>{self.account}")
        task = ET.fromstring(definition.replace("<RunLevel>LeastPrivilege</RunLevel>", ""))
        self.assertTrue(wakeup._matches(task, self.home, self.pythonw, self.sid, self.account))

    def test_disable_removes_owned_task_and_leaves_an_unrelated_task_alone(self):
        self._active.return_value = False
        self.scheduler.side_effect = [self.definition().replace(wakeup._DESCRIPTION, "Other program"),
                                      self.definition(), ""]
        with mock.patch.object(wakeup.journal, "problem"):
            self.assertIn("different Windows task", wakeup.reconcile())
        self.assertEqual(1, self.scheduler.call_count)
        self.assertIn("removed", wakeup.reconcile())
        self.assertIn("Unregister-ScheduledTask", self.scheduler.call_args.args[0])

    def test_source_checkout_does_not_access_the_scheduler(self):
        self._installed_home.return_value = None
        self.assertIsNone(wakeup.reconcile())
        self.assertIsNone(wakeup.check())
        self.scheduler.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows executable path casing")
    def test_python_path_casing_does_not_change_the_launcher(self):
        self.python.touch()
        expected = wakeup._launcher(self.home)
        self.console_python.return_value = str(self.python.with_suffix(".EXE"))
        self.assertEqual(expected, wakeup._launcher(self.home))

    def test_doctor_distinguishes_registration_from_a_recent_tick(self):
        self.scheduler.return_value = self.definition()
        (self.home / wakeup._SCRIPT).write_text(wakeup._launcher(self.home), encoding="utf-8")
        self.assertIn("awaits", wakeup.check().detail)
        now = datetime.now(timezone.utc)
        path = wakeup._receipt(self.home)
        path.parent.mkdir()
        path.write_text(json.dumps({"at": now.isoformat(), "started": False}), encoding="utf-8")
        self.assertTrue(wakeup.check().ok)
        path.write_text(json.dumps({"at": (now - timedelta(hours=1)).isoformat()}), encoding="utf-8")
        self.assertFalse(wakeup.check().ok)

    def test_tick_delegates_to_the_existing_throttled_launcher(self):
        with mock.patch.object(wakeup, "data_home", return_value=self.home), mock.patch(
                "knowitall2.hooks.maybe_start_learner", side_effect=[False, True, OSError("broken")]) as launch:
            for started in (False, True):
                self.assertEqual(0, wakeup.tick())
                self.assertIs(started, json.loads(wakeup._receipt(self.home).read_text())["started"])
            self.assertEqual(1, wakeup.tick())
            self.assertEqual("OSError", json.loads(wakeup._receipt(self.home).read_text())["error"])
        self.assertEqual([mock.call(), mock.call(), mock.call()], launch.call_args_list)

    def test_a_tick_that_starts_an_update_does_not_start_learning_with_the_old_code(self):
        with mock.patch.object(wakeup, "data_home", return_value=self.home), mock.patch(
                "knowitall2.update_check.maybe_update", return_value="automatic"), mock.patch(
                "knowitall2.hooks.maybe_start_learner") as launch:
            self.assertEqual(0, wakeup.tick())
        launch.assert_not_called()
        receipt = json.loads(wakeup._receipt(self.home).read_text())
        self.assertEqual((receipt["started"], receipt["update"]), (False, "automatic"))
