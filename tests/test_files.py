"""Files several processes share: replacing one that is open, reading one being replaced, BOMs, links, modes."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import _support  # noqa: F401

from knowitall2 import connected, conversation_control, conversation_settings, files, known, sources, update_check
from knowitall2.files import FileBusy, changing, is_file, read_bytes, read_text, write_text_atomic, write_text_over
from knowitall2.learning.state import LearnerSettings, LearnerState, config_path, load_settings, save_settings

BOM = "﻿"


class FilesTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "data")})
        self.environment.start()
        self.addCleanup(self.environment.stop)


class ReplacingTests(FilesTestCase):
    def test_a_write_waits_for_a_reader_that_holds_the_file_open(self) -> None:
        # Windows refuses to replace a file another handle has open; the reader lets go after 50 ms.
        target = self.root / "state.json"
        write_text_atomic(target, "{}\n")
        reader = open(target, encoding="utf-8")
        letting_go = threading.Timer(0.05, reader.close)
        letting_go.start()
        try:
            write_text_atomic(target, '{"a": 1}\n')
        finally:
            letting_go.join()
            reader.close()
        self.assertEqual('{"a": 1}\n', target.read_text(encoding="utf-8"))
        self.assertEqual(["state.json"], [path.name for path in self.root.iterdir() if path.is_file()])

    def test_a_reader_racing_a_writer_never_falls_back_to_the_defaults(self) -> None:
        save_settings(LearnerSettings(enabled=True))
        stop = threading.Event()
        failures: list[BaseException] = []

        def rewrite() -> None:
            minutes = 0
            while not stop.is_set():
                minutes += 1
                try:
                    save_settings(LearnerSettings(enabled=True, settle_minutes=minutes))
                except OSError as exc:
                    failures.append(exc)

        writer = threading.Thread(target=rewrite)
        writer.start()
        reads = defaults = 0
        try:
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                reads += 1
                if not load_settings().enabled:
                    defaults += 1
        finally:
            stop.set()
            writer.join()
        self.assertEqual(0, defaults, f"{defaults} of {reads} reads fell back to the defaults")
        self.assertEqual([], failures[:3])

    def test_the_text_is_on_disk_before_it_replaces_the_file(self) -> None:
        # Release-candidate review (R-M3): a crash after the replace but before the text reached the disk left
        # seven README.md files as zeros, and the folders were refused from then on.
        target = self.root / "README.md"
        text = "# What KnowItAll2 knows\n"
        events = []
        real_fsync, real_replace = os.fsync, os.replace

        def fsync(handle: int) -> None:
            events.append(("fsync", os.fstat(handle).st_size))
            real_fsync(handle)

        def replace(source, destination) -> None:
            events.append(("replace", Path(destination).name))
            real_replace(source, destination)

        with mock.patch("os.fsync", fsync), mock.patch("os.replace", replace):
            write_text_atomic(target, text)
        self.assertEqual([("fsync", len(text)), ("replace", "README.md")], events[:2])
        self.assertEqual(text, target.read_text(encoding="utf-8"))

    def test_reading_text_accepts_a_byte_order_mark(self) -> None:
        path = self.root / "notes.txt"
        path.write_bytes((BOM + "first\r\nsecond\n").encode("utf-8"))
        self.assertEqual("first\nsecond\n", read_text(path))

    def test_writing_through_a_link_keeps_the_link(self) -> None:
        real = self.root / "dotfiles" / "CLAUDE.md"
        real.parent.mkdir()
        real.write_text("before\n", encoding="utf-8")
        link = self.root / "CLAUDE.md"
        try:
            os.symlink(real, link)
        except OSError as exc:  # WinError 1314: creating links needs Developer Mode or an administrator
            self.skipTest(f"symbolic links cannot be created here: {exc}")
        write_text_atomic(link, "after\n")
        self.assertTrue(link.is_symlink())
        self.assertEqual("after\n", real.read_text(encoding="utf-8"))
        self.assertEqual(["CLAUDE.md"], [path.name for path in real.parent.iterdir()])

    def test_without_following_links_the_link_itself_is_replaced(self) -> None:
        # For files in repositories, where a cloned link could point anywhere (review 2026-10-11).
        real = self.root / "outside" / "important.conf"
        real.parent.mkdir()
        real.write_text("before\n", encoding="utf-8")
        link = self.root / "general.md"
        try:
            os.symlink(real, link)
        except OSError as exc:
            self.skipTest(f"symbolic links cannot be created here: {exc}")
        write_text_atomic(link, "after\n", follow_links=False)
        self.assertFalse(link.is_symlink())
        self.assertEqual("after\n", link.read_text(encoding="utf-8"))
        self.assertEqual("before\n", real.read_text(encoding="utf-8"))
        if sys.platform != "win32":
            self.assertEqual(0o600, stat.S_IMODE(link.stat().st_mode))   # not the link's own mode

    @unittest.skipIf(sys.platform == "win32", "POSIX file modes")
    def test_a_rewrite_keeps_the_files_mode(self) -> None:
        path = self.root / "settings.json"
        path.write_text("{}\n", encoding="utf-8")
        os.chmod(path, 0o644)
        write_text_atomic(path, '{"a": 1}\n')
        self.assertEqual(0o644, stat.S_IMODE(path.stat().st_mode))
        fresh = self.root / "fresh.json"
        write_text_atomic(fresh, "{}\n")
        self.assertEqual(0o600, stat.S_IMODE(fresh.stat().st_mode))  # a new file stays private


# Another process that replaces a file as Windows does on a busy disk: the old name goes, and the new one comes later.
SLOW_REPLACE = """
import os, sys, time
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from knowitall2 import files
real = os.replace
def replace(source, target):
    os.unlink(target)
    print("missing", flush=True)
    time.sleep(0.4)
    real(source, target)
os.replace = replace
files.write_text_atomic(Path(sys.argv[2]), sys.argv[3])
"""


@unittest.skipUnless(sys.platform == "win32", "only Windows replaces a file in two steps")
class MissingWhileReplacedTests(FilesTestCase):
    """2026-12-24: with a busy disk a file being replaced was missing for tenths of a second, and every
    reader in that time took the defaults."""

    def during_a_slow_replace(self, path: Path, text: str) -> None:
        """Returns while ``path`` is missing."""

        writer = subprocess.Popen([sys.executable, "-B", "-c", SLOW_REPLACE, str(_support.SOURCE_ROOT), str(path), text],
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(writer.stdout.close)
        self.addCleanup(writer.wait)
        self.assertEqual("missing", writer.stdout.readline().strip())

    def test_settings_being_replaced_are_never_the_defaults(self) -> None:
        save_settings(LearnerSettings(enabled=True))
        self.during_a_slow_replace(config_path(), config_path().read_text(encoding="utf-8"))
        self.assertTrue(load_settings().enabled)

    def test_ask_me_first_holds_while_it_is_being_replaced(self) -> None:
        update_check.set_automatic(False)
        path = self.root / "data" / update_check.SETTINGS_FILE
        self.during_a_slow_replace(path, path.read_text(encoding="utf-8"))
        self.assertFalse(update_check.automatic())

    def test_a_connection_being_replaced_is_still_there(self) -> None:
        path = self.root / "data" / "server" / "connection.json"
        write_text_atomic(path, json.dumps({"address": "https://kia.example.lan"}))
        self.during_a_slow_replace(path, path.read_text(encoding="utf-8"))
        self.assertTrue(connected.is_connected())

    def test_a_file_written_under_another_spelling_of_its_folder_is_waited_for(self) -> None:
        path = self.root / "Settings" / "state.json"
        write_text_atomic(path, "before")
        self.during_a_slow_replace(path, "after")
        self.assertEqual(b"after", read_bytes(self.root / "SETTINGS" / ".." / "settings" / "STATE.json"))

    def test_a_save_during_a_replace_keeps_the_other_choices(self) -> None:
        conversation_settings.save(conversation_settings.turned_on(conversation_settings.ConversationSettings()))
        self.during_a_slow_replace(config_path(), config_path().read_text(encoding="utf-8"))
        save_settings(LearnerSettings(enabled=True))
        self.assertTrue(conversation_settings.load().on)
        self.assertTrue(load_settings().enabled)

    def test_a_process_that_ends_while_it_replaces_a_file_leaves_nobody_waiting(self) -> None:
        path = self.root / "state.json"
        write_text_atomic(path, "{}")
        child = ("import os, sys; sys.path.insert(0, sys.argv[1])\nfrom knowitall2.files import changing\n"
                 "with changing(sys.argv[2]):\n    os.unlink(sys.argv[2]); os._exit(0)")
        subprocess.run([sys.executable, "-B", "-c", child, str(_support.SOURCE_ROOT), str(path)], check=True)
        started = time.monotonic()
        with self.assertRaises(FileNotFoundError):
            read_text(path)
        self.assertLess(time.monotonic() - started, files.REPLACING_SECONDS / 2)

    def test_a_file_kept_too_long_is_busy_and_not_missing(self) -> None:
        path, held, done = self.root / "state.json", threading.Event(), threading.Event()

        def hold() -> None:
            with changing(path):
                held.set()
                done.wait(30)

        holder = threading.Thread(target=hold)
        holder.start()
        try:
            held.wait(30)
            with mock.patch.object(files, "REPLACING_SECONDS", 0.05):
                with self.assertRaises(FileBusy):
                    read_text(path)
                self.assertTrue(is_file(path))
        finally:
            done.set()
            holder.join()

    def test_two_choices_saved_at_the_same_time_are_both_kept(self) -> None:
        # Both live in config.json, and each save writes the whole file.
        errors: list[BaseException] = []

        def repeat(save) -> None:
            try:
                for number in range(1, 16):
                    save(number)
            except BaseException as exc:
                errors.append(exc)

        savers = [threading.Thread(target=repeat, args=(save,)) for save in (
            lambda number: save_settings(LearnerSettings(enabled=True, settle_minutes=number)),
            lambda number: known.set_project_enabled(self.root / f"project-{number}", False))]
        for saver in savers:
            saver.start()
        for saver in savers:
            saver.join()
        self.assertEqual([], errors)
        self.assertEqual(15, load_settings().settle_minutes)
        self.assertEqual(15, len(known.project_policies()))


@unittest.skipUnless(sys.platform == "win32", "only Windows replaces a file in two steps")
class AnotherProgramsFileTests(FilesTestCase):
    """Claude Code and Codex replace their own settings files and hold no lock of KnowItAll2's. Measured 2026-12-25:
    a new file made while theirs is missing is refused once theirs is there, or theirs lands on top of it."""

    THEIRS = {"numStartups": 7, "projects": {"C:/work": {"allowedTools": ["Bash"]}}}

    def setUp(self) -> None:
        super().setUp()
        from knowitall2.agents.base import ServerLaunch
        from knowitall2.agents.claude_code import ClaudeCodeAdapter
        from knowitall2.agents.codex import CodexAdapter

        (self.root / ".claude").mkdir()
        (self.root / ".codex").mkdir()
        self.launch = ServerLaunch(sys.executable, ("-m", "knowitall2", "serve"), {})
        self.claude, self.codex = ClaudeCodeAdapter(user_home=self.root), CodexAdapter(user_home=self.root)

    def their_replace_ends(self, path: Path, content: str, *, after: bool = False):
        """Their file is missing now, and is there just before (or ``after``) the next file is put in place."""

        path.unlink(missing_ok=True)
        waiting = [True]

        def around(real):
            def move(source, target):
                ours = Path(target) == path and waiting and waiting.pop()
                if ours and not after:
                    path.write_text(content, encoding="utf-8")
                real(source, target)
                if ours and after:
                    path.write_text(content, encoding="utf-8")
            return move

        patches = mock.patch.multiple(os, replace=around(os.replace), rename=around(os.rename))
        patches.start()
        self.addCleanup(patches.stop)

    def test_claude_codes_settings_are_kept_and_the_entry_is_added(self) -> None:
        for after in (False, True):
            with self.subTest(after=after):
                self.their_replace_ends(self.claude.config_path, json.dumps(self.THEIRS), after=after)
                self.claude._register_server(self.launch)
                saved = json.loads(self.claude.config_path.read_text(encoding="utf-8"))
                self.assertIn("knowitall2", saved.pop("mcpServers"))
                self.assertEqual(self.THEIRS, saved)

    def test_codexs_settings_are_kept_and_the_entry_is_added(self) -> None:
        for after in (False, True):
            with self.subTest(after=after):
                self.their_replace_ends(self.codex.config_path, 'model = "gpt-5"\n', after=after)
                self.codex._register_server(self.launch)
                saved = self.codex.config_path.read_text(encoding="utf-8")
                self.assertTrue(saved.startswith('model = "gpt-5"\n'), saved)
                self.assertIn("[mcp_servers.knowitall2]", saved)

    def test_the_users_own_instructions_are_kept(self) -> None:
        from knowitall2.agents import instructions

        path = self.root / ".claude" / "CLAUDE.md"
        for after in (False, True):
            with self.subTest(after=after):
                self.their_replace_ends(path, "# My rules\n", after=after)
                instructions.install(path)
                saved = path.read_text(encoding="utf-8")
                self.assertTrue(saved.startswith("# My rules\n"), saved)
                self.assertIn(instructions.BEGIN, saved)

    def test_a_file_that_comes_back_in_time_is_never_touched(self) -> None:
        path, theirs = self.root / "settings.json", self.root / "theirs.tmp"
        theirs.write_text("theirs", encoding="utf-8")   # they put a whole file in place; written here it is empty first
        coming = threading.Timer(0.2, os.replace, args=(theirs, path))
        coming.start()
        with mock.patch.object(files, "NEW_FILE_SECONDS", 5.0), mock.patch.object(files, "_put") as put:
            self.assertFalse(write_text_over(path, "", "ours"))
        coming.join()
        put.assert_not_called()


class WritingOverTests(FilesTestCase):
    def test_a_missing_an_empty_and_an_unchanged_file_are_written(self) -> None:
        path = self.root / "new" / "settings.json"
        self.assertTrue(write_text_over(path, "", "one\n"))
        self.assertTrue(write_text_over(path, "one\n", "two\n"))
        self.assertEqual("two\n", path.read_text(encoding="utf-8"))
        path.write_text("", encoding="utf-8")
        self.assertTrue(write_text_over(path, "", "three\n"))
        self.assertEqual("three\n", path.read_text(encoding="utf-8"))
        self.assertEqual(["settings.json"], [item.name for item in path.parent.iterdir()])


class MissingFileTests(FilesTestCase):
    def test_a_file_that_does_not_exist_is_answered_at_once(self) -> None:
        # Many callers ask for a file that is usually not there, some on every search.
        path = self.root / "data" / "none.json"
        started = time.monotonic()
        for _ in range(20):
            with self.assertRaises(FileNotFoundError):
                read_text(path)
            self.assertFalse(is_file(path))
        self.assertLess(time.monotonic() - started, 2.0)   # one wait for a busy file alone takes a second
        self.assertEqual(LearnerSettings(), load_settings())
        self.assertTrue(update_check.automatic())
        self.assertFalse(is_file(self.root))


class UnreadableIsNotEmptyTests(FilesTestCase):
    """A file that is there but cannot be read now: whoever saves it again must not write defaults over it."""

    def setUp(self) -> None:
        super().setUp()
        save_settings(LearnerSettings(enabled=True, settle_minutes=45))
        conversation_settings.save(conversation_settings.turned_on(conversation_settings.ConversationSettings()))
        self.before = config_path().read_bytes()

    def unreadable(self):
        return mock.patch.object(files, "_settled", side_effect=FileBusy("in use"))

    def test_no_choice_is_written_over_settings_that_cannot_be_read(self) -> None:
        with self.unreadable():
            self.assertFalse(load_settings().enabled)   # who only reads goes on with the defaults
            for save in (lambda: load_settings(to_change=True), lambda: save_settings(LearnerSettings()),
                         lambda: conversation_control.change(on=True), lambda: known.set_enabled(False),
                         lambda: known.set_project_enabled(self.root, False)):
                with self.assertRaises(FileBusy):
                    save()
        self.assertEqual(self.before, config_path().read_bytes())

    def test_the_command_says_so_and_changes_nothing(self) -> None:
        from knowitall2.cli import main

        with self.unreadable(), mock.patch("sys.stderr") as said:
            self.assertEqual(1, main(["learn", "--disable"]))
        self.assertIn("could not be changed", "".join(str(call.args[0]) for call in said.write.call_args_list))
        self.assertEqual(self.before, config_path().read_bytes())

    def test_learnings_progress_is_not_written_over(self) -> None:
        state = LearnerState()
        state.fingerprints.append("one")
        state.save()
        with self.unreadable():
            unread = LearnerState()
        with self.assertRaises(OSError):
            unread.save()
        self.assertEqual(["one"], LearnerState().fingerprints)

    def test_linked_sources_are_not_written_over(self) -> None:
        sources._save_links([{"id": "nms"}])
        with self.unreadable():
            self.assertEqual([], sources.links())
            with self.assertRaises(sources.SourceError):
                sources._update("nms", enabled=True)
        self.assertEqual([{"id": "nms"}], sources.links())


class ByteOrderMarkTests(FilesTestCase):
    """Windows editors may save a UTF-8 file with a byte order mark; it must not change what the file says."""

    def test_settings_saved_with_a_bom_are_honoured(self) -> None:
        config = self.root / "data" / "config.json"
        config.parent.mkdir(parents=True)
        config.write_bytes((BOM + json.dumps({"theme": "dark", "learning": {"enabled": True}})).encode("utf-8"))
        self.assertTrue(load_settings().enabled)
        save_settings(LearnerSettings(enabled=True, settle_minutes=5))
        saved = json.loads(config.read_text(encoding="utf-8"))
        self.assertEqual("dark", saved["theme"])  # the rest of the file is kept
        self.assertEqual(5, saved["learning"]["settle_minutes"])

    def test_a_connection_saved_with_a_bom_still_counts_and_its_key_is_clean(self) -> None:
        server = self.root / "data" / "server"
        (server / "keys").mkdir(parents=True)
        (server / "connection.json").write_bytes((BOM + json.dumps({"address": "https://kia.example.lan"}))
                                                 .encode("utf-8"))
        (server / "keys" / "codex.key").write_bytes((BOM + "kia_secret_value\r\n").encode("utf-8"))
        self.assertTrue(connected.is_connected())
        found = connected.load()
        self.assertIsNotNone(found)
        self.assertEqual("https://kia.example.lan", found.address)
        self.assertEqual({"codex": "kia_secret_value"}, found.keys)


if __name__ == "__main__":
    unittest.main()
