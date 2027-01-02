"""Client-local helper setup and accounting. No provider calls."""
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from knowitall2 import cli
from knowitall2.app import relay
from knowitall2.learning import api_engine, extractor, helper_key, helper_settings, helpers, ledger, state
from knowitall2.memory import MemoryInputError


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root)}))
        for name in (helper_key.KEY_ENV, helper_key.FILE_ENV):
            os.environ.pop(name, None)
        self.send = api_engine._post
        self.post = self.enterContext(mock.patch.object(api_engine, "_post", return_value={"input_tokens": 3}))

    def cli(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(code, cli.main(["helpers", *args]))
        return json.loads(out.getvalue())

    def test_fresh_and_legacy_migration_and_rollback(self):
        state.save_settings(state.LearnerSettings(enabled=True))
        fresh = self.cli("status")
        self.assertFalse(fresh["active"])
        self.assertTrue(fresh["preferences"]["fallback"])
        self.assertEqual("high", fresh["preferences"]["quick_effort"])
        old = state.LearnerSettings(enabled=True, api_quick_model="gpt-6-luna", api_limit_usd=2)
        state.save_settings(old)
        self.assertTrue(self.cli("status")["active"])
        self.cli("configure", "--enabled", "off")
        state.save_settings(old)  # stale learner save must not undo the switch
        raw = json.loads(state.config_path().read_text())
        self.assertEqual("", raw["learning"]["api_quick_model"])
        raw["learning"] = {"enabled": True}  # old client replaces the whole section
        state.config_path().write_text(json.dumps(raw))
        self.assertFalse(state.load_settings().api_active)
        self.cli("configure", "--enabled", "on")
        current = state.load_settings()
        self.assertEqual(("gpt-6-luna", "", "medium", False),
                         (current.api_quick_model, current.api_filing_model, current.api_quick_effort,
                          current.api_fallback))
        raw["api_helpers"]["enabled"] = "false"
        raw["learning"]["api_quick_model"] = "gpt-6-luna"
        state.config_path().write_text(json.dumps(raw))
        self.assertFalse(state.load_settings().api_active)
        self.post.assert_not_called()

    def test_two_homes_and_restart(self):
        self.cli("configure", "--enabled", "on", code=1)
        self.cli("configure", "--quick", "agent", "--filing-effort", "xhigh",
                 "--enabled", "on", "--limit-usd", "2")
        self.assertFalse(self.cli("status")["active"])  # does not grant learning consent
        s = state.load_settings()
        s.enabled = True
        state.save_settings(s)
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "second")}):
            self.assertFalse(self.cli("status")["preferences"]["enabled"])
            self.cli("configure", "--limit-usd", "5")
        self.assertTrue(self.cli("status")["active"])
        self.assertEqual(("", "xhigh", 2), (s.api_quick_model, s.api_filing_effort, s.api_limit_usd))
        self.post.assert_not_called()

    def test_mounted_key_rotated_missing_and_overriding_environment(self):
        path = self.root / "mounted"
        os.environ[helper_key.FILE_ENV] = str(path)
        os.environ[helper_key.KEY_ENV] = "fake-env"
        self.assertNotIn(helper_key.FILE_ENV, extractor.engine_environment())
        for fake in ("first-test-value", "rotated-test-value"):
            path.write_text(fake + "\n")
            self.assertNotIn(fake, json.dumps(self.cli("status")))
            self.cli("test")
            self.assertEqual(("/input_tokens", {"model": "gpt-5.6-luna", "input": "Connection test."}, fake),
                             self.post.call_args.args)
        path.unlink()
        self.cli("test", code=1)
        self.assertEqual(2, self.post.call_count)
        self.assertFalse(api_engine._path().exists())

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_per_user_protection_and_removal(self):
        fake = "sample-placeholder-value"
        self.assertTrue(helpers.action("connect", {"key": fake})["key_available"])
        self.assertNotIn(fake, helper_key._path().read_text())
        self.assertNotIn(fake, json.dumps(self.cli("status")))
        self.assertEqual(("windows", fake), helper_key.resolve())
        helper_key._path().write_text("invalid")
        self.assertEqual(("windows", ""), helper_key.resolve())
        self.assertFalse(helpers.action("remove", {})["saved_key"])

    def test_strict_validation_and_no_relay_changes(self):
        for change in ({"quick_effort": "other"}, {"enabled": 1}, {"limit_usd": True},
                       {"quick_model": ["bad"]}, {"key": "unexpected"}):
            with self.assertRaises(MemoryInputError):
                helper_settings.configure(change)
        self.assertEqual(404, relay.answer("/api/learning/helpers")[0])
        code, data = relay.answer("/api/learning")
        self.assertEqual(200, code)
        self.assertNotIn("api_learning", data)
        self.assertFalse(any(k.startswith("api_") for k in data["settings"]))

    def test_explicit_generation_rejection_and_transport_ambiguity(self):
        with mock.patch("knowitall2.learning.api_engine.http.client.HTTPSConnection") as factory:
            connection = factory.return_value
            for code in (400, 401, 403, 429, 500):
                connection.getresponse.return_value.status = code
                with self.assertRaises(extractor.ExtractionError) as failed:
                    self.send("", {}, "test")
                self.assertEqual(code == 500, failed.exception.attempted)
            connection.connect.side_effect = OSError("sample")
            with self.assertRaises(extractor.ExtractionError) as failed:
                self.send("", {}, "test")
            self.assertFalse(failed.exception.attempted)

    def test_dated_native_baseline_and_fallback_are_separate(self):
        engine = mock.Mock()
        engine.name = "codex-cli"
        with ledger.context(purpose="transcript-quick"):
            for value in (120, 140, 500):
                engine.last_usage = {"total_tokens": value}
                ledger.end(ledger.start(engine), engine, outcome="ok", category="ok", launch="confirmed")
            helper_settings.configure({"enabled": True, "limit_usd": 1})
            with ledger.context(helper_fallback="quick"):
                ledger.start(engine)
            with ledger.context(native_engine="codex-cli", helper_effort="high"):
                engine.name, engine.model = "openai-quick", "gpt-5.6-luna"
                engine.last_usage, engine.api_payer = {"total_tokens": 10}, "openai"
                ledger.end(ledger.start(engine), engine, outcome="ok", category="ok", launch="confirmed")
        fallback, success = helpers.status()["recent"]
        self.assertEqual(1, fallback["fallbacks"])
        self.assertEqual((140, 3, 1), (success["estimated_native_tokens"], success["baseline"]["samples"],
                                       success["openai"]))

    def test_existing_receipts_are_counted_by_utc_month_and_client(self):
        self.cli("configure", "--limit-usd", "2")
        self.enterContext(mock.patch.object(api_engine, "_now", return_value=datetime(2027, 1, 3, tzinfo=timezone.utc)))
        path = api_engine._path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE calls (attempt TEXT PRIMARY KEY, model TEXT NOT NULL, "
                       "amount INTEGER NOT NULL CHECK(amount >= 0), payer TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP)")
            db.executemany("INSERT INTO calls VALUES (?, 'gpt-5.6-luna', ?, ?, ?)", [
                ("prior", 900000000, "developer", "2026-12-31 23:59:59"),
                ("paid", 500000000, "developer", "2027-01-01 00:00:00"),
                ("unknown", 250000000, "unknown", "2027-01-01 00:00:01"),
                ("unrecognized", 250000000, "other", "2027-01-01 01:00:00"),
                ("pending", 125000000, None, "2027-01-01 02:00:00"),
                ("free", 1500000000, "openai", "2027-01-02 02:00:00"),
            ])
        view = self.cli("status")
        self.assertEqual("2027-01", view["month_utc"])
        self.assertEqual((1.125, 0.875, 0.5, 0.5, 0.125, 1.5), tuple(view[k + "_usd"] for k in
                         ("used", "remaining", "developer", "unknown", "reserved", "complimentary")))
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "other")}):
            self.assertEqual(0, self.cli("status")["used_usd"])
        self.assertEqual(0, self.cli("configure", "--limit-usd", "1")["remaining_usd"])
        self.assertEqual(1.125, self.cli("configure", "--enabled", "off")["used_usd"])
        self.post.assert_not_called()
