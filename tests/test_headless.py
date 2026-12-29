"""Failure paths for a headless profile. Never run setup on the host's agent homes."""

import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, call, patch

from knowitall2 import connected, headless
from knowitall2.memory import Memory
from knowitall2.paths import database_path
from knowitall2.store import Store


class HeadlessTests(unittest.TestCase):
    url = "https://memory.example.test"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, KNOWITALL2_HOME=str(self.root),
                                     KNOWITALL2_JOIN_DIR=str(self.root), KNOWITALL2_SERVER=self.url))

    def test_no_local_data_decision(self):
        for name in headless.PROGRAMS:
            (self.root / name).write_text(name)
        with closing(Store.open(database_path())) as store:
            Memory(store).remember("The fixture is Maplewood.", scope="global")
        with self.assertRaisesRegex(headless.Problem, "local memories"):
            headless.initialize(self.url)

    def test_only_missing_agent_needs_code_after_partial_success(self):
        current = connected.Connection(self.url, {"codex": "fixture"})
        with self.assertRaisesRegex(headless.Problem, "claude-code"):
            headless.codes_for(current)
        (self.root / "claude-code").write_text("second\n")
        self.assertEqual(headless.codes_for(current), {"claude-code": "second"})
        (self.root / "codex").write_text("second")
        with self.assertRaisesRegex(headless.Problem, "separate"):
            headless.codes_for(None)

    def test_interrupted_first_join_does_not_redeem_again(self):
        connected.save_key("codex", "fixture")
        with self.assertRaisesRegex(headless.Problem, "Incomplete connection"):
            headless.initialize(self.url)

    def test_no_server_switch_or_silent_database_replacement(self):
        connected.folder().mkdir()
        (connected.folder() / "connection.json").write_text('{"address":"https://memory.example.test"}')
        with self.assertRaisesRegex(headless.Problem, "differs"):
            headless.initialize("https://other.example.test")
        with self.assertRaisesRegex(headless.Problem, "Missing connected database"):
            headless.initialize(self.url)
        self.assertFalse(database_path().exists())

    def test_no_implicit_cleartext_or_embedded_credentials(self):
        self.assertEqual(headless.address(), self.url)
        for url in ("http://example.test", "https://user@example.test", self.url + "?key=example"):
            with patch.dict(os.environ, KNOWITALL2_SERVER=url, KNOWITALL2_ALLOW_HTTP=""):
                with self.assertRaises(headless.Problem):
                    headless.address()

    def test_stale_worker(self):
        with headless.RunLock(headless.worker_lock()):
            (self.root / "headless.until").write_text("0")
            with self.assertRaisesRegex(headless.Problem, "overdue"):
                headless.health(self.url, ready=False)

    def connected_home(self):
        with closing(Store.open(database_path())) as store:
            with store.transaction():
                store.set_meta(headless.TRACK_KEY, "1")
        for name in headless.PROGRAMS:
            connected.save_key(name, "fixture-" + name)
        (connected.folder() / "connection.json").write_text('{"address":"https://memory.example.test"}')

    def test_broken_config_blocks_init_but_existing_worker_can_sync(self):
        self.connected_home()
        with patch.object(headless, "setup_agents", side_effect=ValueError("config")):
            with self.assertRaises(ValueError):
                headless.initialize(self.url)
            headless.initialize(self.url, worker=True)

    def test_failed_pass_then_revoked_key_and_recovery(self):
        self.connected_home()
        heartbeat = self.root / "headless.until"
        stop = Mock()
        stop.is_set.side_effect = [False, False, True]
        beats = []
        stop.wait.side_effect = lambda _: beats.append(heartbeat.exists())
        reports = [OSError("busy"), connected.SyncReport(status=401), connected.SyncReport()]
        with patch.object(connected, "sync_now", side_effect=reports) as sync, \
                patch.object(headless, "maybe_start_learner") as wake:
            headless.run(self.url, 5, stop)
        self.assertEqual([c.kwargs["agent"] for c in sync.call_args_list], ["codex", "codex", "claude-code"])
        self.assertEqual(beats, [False, True])
        self.assertEqual(stop.wait.call_args_list, [call(5), call(5)])
        wake.assert_called_once_with()

    def test_identity_loss_and_reported_store_failure_do_not_renew_health(self):
        self.connected_home()
        stop = Mock()
        stop.is_set.side_effect = [False, False, True]
        key = connected.folder() / "keys" / "codex.key"
        stop.wait.side_effect = lambda _: key.unlink(missing_ok=True)
        with patch.object(connected, "sync_now", return_value=connected.SyncReport(problem_kind="store")) as sync, \
                patch.object(headless, "maybe_start_learner") as wake:
            headless.run(self.url, 5, stop)
        sync.assert_called_once()
        wake.assert_not_called()
        self.assertFalse((self.root / "headless.until").exists())
