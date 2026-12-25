"""Where a linked source's credential comes from: typed, a password manager's command, or an environment variable.
Values never reach messages, agents or the memory; only the user (the command line) sets where they come from."""

import contextlib
import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from test_source_recipes import PROJECTS, TOKEN, FakeServers

from knowitall2 import cli, sources, sync
from knowitall2.mcp_server import _sources
from knowitall2.memory import Memory, MemoryInputError
from knowitall2.paths import database_path
from knowitall2.sources import credentials
from knowitall2.sources.http import HttpClient, JsonClient, SourceError, echoed, secret_parts
from knowitall2.store import Store

HEADER = {"type": "header", "name": "PRIVATE-TOKEN"}


def printing(text, *, code=0, error=""):
    """A command that prints text (and error output) and exits with code: a stand-in for a password manager."""

    script = (f"import sys; sys.stderr.write({error!r}); sys.stdout.buffer.write({text.encode()!r}); "
              f"sys.stdout.flush(); sys.exit({code})")
    return [sys.executable, "-c", script]


def running(pid):
    """Whether a process is still running (without signalling it)."""

    if os.name == "nt":
        import ctypes

        kernel = ctypes.WinDLL("kernel32")
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x00100000, False, pid)   # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0) != 0
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        return "zombie" not in Path(f"/proc/{pid}/status").read_text()
    except ProcessLookupError:
        return False   # it ended while its status was being read
    except FileNotFoundError:
        return not Path("/proc/self/status").exists()   # it ended just now, or this system has no /proc


def vault(folder, value):
    """A password manager holding value: the command names an item, and the value is only in the vault."""

    path = Path(folder) / "vault.txt"
    path.write_text(value, encoding="utf-8", newline="")
    return [sys.executable, "-c", "import sys; sys.stdout.buffer.write(open(sys.argv[1], 'rb').read())", str(path)]


class CredentialTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(Path(self.temporary.name) / "home")})
        self.environment.start()
        self.fake = FakeServers()
        self.store = Store.open(database_path())
        sync.set_tracking(self.store, True)
        self.memory = Memory(self.store, agent="codex")
        self.item = sources.add("http", self.fake.url + "/code", "Code", HEADER)

    def tearDown(self):
        self.store.close()
        self.fake.close()
        self.environment.stop()
        self.temporary.cleanup()

    def secret_file(self):
        return sources.folder() / f"{self.item['id']}.secret"

    def test_a_password_manager_command_gives_the_credential_at_each_use_and_nothing_is_stored(self):
        sources.set_credential(self.item["id"], "typed-first")
        self.assertTrue(self.secret_file().exists())
        sources.set_credential_source(self.item["id"], {"from": "command", "argv": vault(self.temporary.name, TOKEN + "\n")})
        self.assertFalse(self.secret_file().exists())   # the typed copy is gone
        self.assertEqual(3, sources.set_plan(self.store, self.item["id"], PROJECTS).devices)
        stored = (sources.folder() / sources.LINKS_FILE).read_text(encoding="utf-8")
        self.assertNotIn(TOKEN, stored)
        self.assertNotIn(TOKEN, sources.describe_links())
        mine, agents = sources.describe_links(), sources.describe_links(full=False)
        self.assertIn("vault.txt", mine)
        self.assertIn(Path(sys.executable).name.casefold(), agents.casefold())   # Windows names ignore case
        self.assertNotIn("vault.txt", agents)   # an agent sees the program, not the command
        sources.set_credential(self.item["id"], TOKEN)   # and back to typed
        self.assertEqual("typed", sources.link(self.item["id"])["credential"]["from"])

    def test_the_program_is_kept_as_a_full_path_and_must_exist(self):
        found = credentials.checked({"from": "command", "argv": [Path(sys.executable).name, "-c", "pass"]})
        self.assertTrue(Path(found["argv"][0]).is_absolute())
        with self.assertRaises(SourceError):
            credentials.checked({"from": "command", "argv": ["no-such-password-manager-xyz", "get"]})
        with self.assertRaises(SourceError):
            credentials.checked({"from": "env", "name": "A=B"})
        with self.assertRaises(SourceError):
            credentials.checked({"from": "env", "name": "TOKEN", "username": "a:b"})

    def test_an_environment_variable_and_a_username(self):
        sources.set_credential_source(self.item["id"], {"from": "env", "name": "KNOWITALL2_TEST_TOKEN"})
        with self.assertRaises(SourceError) as caught:
            sources.set_plan(self.store, self.item["id"], PROJECTS)
        self.assertIn("KNOWITALL2_TEST_TOKEN is not set", str(caught.exception))
        with mock.patch.dict(os.environ, {"KNOWITALL2_TEST_TOKEN": TOKEN}):
            self.assertEqual(3, sources.set_plan(self.store, self.item["id"], PROJECTS).devices)
        item = {"id": "src-x", "name": "x", "credential": {"from": "env", "name": "KNOWITALL2_TEST_PW",
                                                            "username": "reader"}}
        with mock.patch.dict(os.environ, {"KNOWITALL2_TEST_PW": "  pass word  "}):
            self.assertEqual("reader:  pass word  ", credentials.resolve(item, typed=None, cwd=sources.folder()))

    def test_what_a_command_prints_is_taken_exactly_and_must_be_one_line(self):
        def resolve(argv, **options):
            return credentials.resolve({"id": "src-x", "name": "x", "credential": {"from": "command", "argv": argv}},
                                       typed=None, cwd=sources.folder(), **options)

        self.assertEqual(" spaced token ", resolve(printing(" spaced token \r\n")))
        flood = [sys.executable, "-c", f"import sys; sys.stdout.write('x' * {credentials.MAX_OUTPUT_BYTES + 10})"]
        for bad in (printing(""), printing("\n"), printing("two\nlines\n"), flood):
            with self.subTest(bad=bad[-1][:60]):
                with self.assertRaises(SourceError):
                    resolve(bad)
        with self.assertRaises(SourceError) as caught:
            resolve(printing(TOKEN, code=3, error=f"denied for {TOKEN}"))
        self.assertIn("exit 3", str(caught.exception))
        self.assertIn("--check", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_a_check_shows_the_commands_errors_without_the_value(self):
        sources.set_credential_source(self.item["id"], {"from": "command", "argv": printing(
            TOKEN, error=f"unlocked; token {TOKEN} handed over\n")})
        shown = io.StringIO()
        with contextlib.redirect_stderr(shown), mock.patch.object(credentials, "_interactive", return_value=True):
            self.assertIn("read at each use", sources.check_credential(self.item["id"]))
        self.assertIn("handed over", shown.getvalue())   # a person at a terminal sees why
        self.assertNotIn(TOKEN, shown.getvalue())
        # A failing helper's output may hold a secret nothing recognizes: a program (an agent) never sees it.
        sources.set_credential_source(self.item["id"], {"from": "command", "argv": printing(
            "", code=2, error="cannot unlock with S3cr3tUnlabelled\n")})
        shown = io.StringIO()
        with contextlib.redirect_stderr(shown), self.assertRaises(SourceError):
            sources.check_credential(self.item["id"])
        self.assertNotIn("S3cr3tUnlabelled", shown.getvalue())
        self.assertIn("only when a person", shown.getvalue())

    def test_a_new_command_that_fails_changes_nothing_from_the_command_line(self):
        sources.set_credential(self.item["id"], TOKEN)
        with self.assertRaises(SourceError):
            sources.set_credential_source(self.item["id"], {"from": "command", "argv": printing("", code=1)},
                                          check=True)
        self.assertTrue(self.secret_file().exists())
        self.assertEqual("typed", sources.link(self.item["id"])["credential"]["from"])

    def test_a_command_that_waits_is_stopped_with_what_it_started(self):
        marker = Path(self.temporary.name) / "child.pid"
        child = f"import os, time; open({str(marker)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
        for wait in ("time.sleep(60)", "pass"):   # the command still running, or ended with its child holding on
            with self.subTest(wait=wait):
                marker.unlink(missing_ok=True)
                waiting = [sys.executable, "-c", f"import subprocess, sys, time; "
                           f"subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(1); {wait}"]
                item = {"id": "src-x", "name": "x", "credential": {"from": "command", "argv": waiting}}
                started = time.monotonic()
                with self.assertRaises(SourceError) as caught:
                    credentials.resolve(item, typed=None, cwd=sources.folder(), seconds=3)
                self.assertLess(time.monotonic() - started, 20)
                self.assertIn("longer than 3 seconds", str(caught.exception))
                pid, until = int(marker.read_text()), time.monotonic() + 5
                while running(pid) and time.monotonic() < until:
                    time.sleep(0.1)
                self.assertFalse(running(pid), "the command's child was left running")

    def test_an_answer_whose_headers_repeat_the_credential_is_refused(self):
        sources.set_credential(self.item["id"], TOKEN)
        with self.assertRaises(SourceError) as caught:
            sources.probe(self.item["id"], "/api/v4/header-echo")
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_queueing_a_plan_does_not_run_the_command_and_a_failing_poll_says_how_to_check(self):
        sources.set_credential_source(self.item["id"], {"from": "command", "argv": printing("", code=1)})
        sources.queue_plan(self.item["id"], PROJECTS)   # only checks that a credential is set
        [report] = sources.poll_due(self.store)
        self.assertIn("exit 1", report.error)
        self.assertIn(f"knowitall2 source credential {self.item['id']} --check", report.error)
        self.assertEqual([], self.store.observations())

    def test_an_agent_cannot_change_how_a_link_with_a_credential_signs_in(self):
        arguments = {"action": "add", "type": "http", "url": self.fake.url + "/code",
                     "auth": {"type": "query", "name": "key"}}
        self.assertIn("Added", _sources(self.memory, arguments, Path.cwd()))   # no credential yet: allowed
        sources.set_credential(self.item["id"], TOKEN)
        arguments["auth"] = HEADER
        with self.assertRaises(MemoryInputError) as caught:
            _sources(self.memory, arguments, Path.cwd())
        self.assertIn("changed only by the user", str(caught.exception))
        self.assertEqual("query", sources.link(self.item["id"])["auth"]["type"])
        sources.add("http", self.fake.url + "/code", auth=HEADER)   # the user may
        self.assertEqual("header", sources.link(self.item["id"])["auth"]["type"])
        listed = _sources(self.memory, {"action": "list"}, Path.cwd())
        self.assertIn("typed, kept in a file", listed)

    def test_the_command_line_sets_a_command_with_a_username(self):
        with contextlib.redirect_stdout(io.StringIO()) as said:
            code = cli.main(["source", "credential", self.item["id"], "--username", "reader", "--command",
                             *vault(self.temporary.name, "pw-123456\n")])
        self.assertEqual(0, code, said.getvalue())
        found = sources.link(self.item["id"])["credential"]
        self.assertEqual(("command", "reader", "-c"), (found["from"], found["username"], found["argv"][1]))
        self.assertNotIn("pw-123456", (sources.folder() / sources.LINKS_FILE).read_text(encoding="utf-8"))
        self.assertIn("Got a credential", said.getvalue())
        self.assertNotIn("pw-123456", said.getvalue())

    def test_answers_that_repeat_a_credential_or_a_session_are_refused(self):
        self.assertEqual(["reader:pw-123456", "pw-123456"], secret_parts("reader:pw-123456", "vcenter"))
        self.assertTrue(echoed('{"a": "pw-123456"}', secret_parts("reader:pw-123456", "basic")))
        self.assertFalse(echoed('{"a": "fine"}', secret_parts("reader:pw-123456", "basic")))
        client = HttpClient(self.fake.url, auth=HEADER, secret="token-abc")
        client.session_secrets.append("session-0123456789")
        with self.assertRaises(SourceError):
            client._refuse_echo(b'{"value": "session-0123456789"}')
        echoing = JsonClient(self.fake.url + "/code", headers={"PRIVATE-TOKEN": TOKEN}, secret=TOKEN)
        with self.assertRaises(SourceError):
            echoing.get("/api/v4/echo")

    @unittest.skipUnless(os.name == "nt", "Windows batch files")
    def test_a_windows_batch_file_works_unless_cmd_would_read_its_arguments(self):
        batch = Path(self.temporary.name) / "vault.cmd"
        batch.write_text(f"@echo {TOKEN}\r\n", encoding="ascii")
        sources.set_credential_source(self.item["id"], {"from": "command", "argv": [str(batch), "item one"]})
        self.assertEqual(3, sources.set_plan(self.store, self.item["id"], PROJECTS).devices)
        with self.assertRaises(SourceError) as caught:
            credentials.checked({"from": "command", "argv": [str(batch), "%PATH%"]})
        self.assertIn("PowerShell", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
