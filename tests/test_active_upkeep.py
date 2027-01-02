"""Only shared upkeep follows the last interactive prompt on the computer holding the turn."""

import json
import os
import tempfile
import time
import unittest
from collections import Counter
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import _support  # noqa: F401
from test_engines import Engine, MODEL, router, settings

from knowitall2 import cli, hooks
from knowitall2.app import api
from knowitall2.learning import command, engines, state
from knowitall2.learning.engines import CLAUDE, CODEX, note_prompt


class AutomaticUpkeep(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.enterContext(mock.patch.dict(os.environ, {"KNOWITALL2_HOME": home.name}))
        self.claude, self.codex = Engine(CLAUDE, model="sonnet"), Engine(CODEX, model=MODEL)
        self.both = {CLAUDE: self.claude, CODEX: self.codex}
        self.settings = settings()
        self.routes = router(self.settings, self.claude, self.both)
        self.now = time.time() - 10

    def prompt(self, backend, ago=0):
        agent = "codex" if backend == CODEX else "claude-code"
        note_prompt(agent)
        path = self.home / "learner" / f"prompt-{backend}"
        os.utime(path, (self.now - ago, self.now - ago))
        self.assertEqual(b"", path.read_bytes())

    def test_latest_prompt_wins_both_ways_and_ties_favor_the_primary(self):
        self.prompt(CLAUDE, 60)
        self.prompt(CODEX, 30)
        self.assertIs(self.codex, self.routes.upkeep())
        self.assertIs(self.claude, self.routes.for_source("claude-code").engine)
        self.assertIs(self.claude, command._attached_engine(self.routes, Counter({CLAUDE: 1})))
        self.prompt(CLAUDE)
        self.assertIs(self.claude, self.routes.upkeep())
        self.assertIs(self.codex, self.routes.for_source("codex").engine)
        self.prompt(CODEX)
        self.assertIs(self.claude, self.routes.upkeep())
        self.assertIs(self.codex, router(settings(backend=CODEX), self.codex, self.both).upkeep())

    def test_idle_future_and_another_computer_do_not_change_the_default(self):
        for ago in (90 * 60, -3600):
            self.prompt(CODEX, ago)
            self.assertIs(self.claude, self.routes.upkeep())
        self.prompt(CODEX)
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.home / "other")}):
            self.assertIs(self.claude, self.routes.upkeep())
        self.assertIs(self.codex, self.routes.upkeep())

    def test_only_another_recent_agent_can_step_in_and_never_for_chats(self):
        self.prompt(CODEX)
        builds = []
        paused = router(self.settings, self.claude, self.both, builds=builds, paused={CODEX: {"retry_at": "later"}})
        missing = router(self.settings, self.claude, {CLAUDE: self.claude})
        self.assertIsNone(paused.upkeep())
        self.assertIsNone(missing.upkeep())
        self.prompt(CLAUDE, 60)
        self.assertIs(self.claude, missing.upkeep())
        self.assertIs(self.claude, paused.upkeep())
        self.assertIsNone(paused.for_source("codex").engine)
        self.assertIsNone(command._attached_engine(paused, Counter({CODEX: 1})))
        self.assertEqual([], builds)
        paused.block(CLAUDE, "signed out")
        self.assertIsNone(paused.upkeep())
        covered = router(self.settings, self.claude, self.both, covered=True, paused={CODEX: {"retry_at": "later"}})
        self.assertIs(self.claude, covered.for_source("codex").engine)
        self.prompt(CLAUDE, 7200)
        self.assertIsNone(covered.upkeep())

    def test_explicit_single_engine_and_original_agent_review_with_api_helpers(self):
        self.prompt(CODEX)
        self.settings.route_by_source = False
        self.assertIs(self.claude, self.routes.upkeep())
        for option in ("api_quick_model", "api_filing_model"):
            chosen = settings(route_by_source=False, **{option: "test"})
            routes = router(chosen, self.claude, self.both, paused={CLAUDE: {"retry_at": "later"}}, covered=True)
            self.assertIs(self.codex, routes.upkeep())
            self.assertIsNone(routes.for_source("claude-code").engine)
            self.assertEqual(0, chosen.api_limit_usd)

    def test_saved_helpers_and_prompt_commands_keep_work_separate(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from knowitall2.learning import helpers

        self.settings.route_by_source = False
        state.save_settings(self.settings)
        with redirect_stdout(StringIO()):
            self.assertEqual(0, cli.main(["helpers", "configure", "--enabled", "on", "--limit-usd", "2",
                                          "--filing", "agent"]))
        self.assertEqual(0, cli.main(["note-prompt", "codex"]))
        active = state.load_settings()
        routes = router(active, self.claude, self.both, covered=True)
        self.assertIs(self.codex, routes.upkeep())
        self.assertIs(self.claude, routes.for_source("claude-code").engine)
        self.assertIs(self.claude, command._attached_engine(routes, Counter({CLAUDE: 1})))
        self.assertEqual(("gpt-5.6-luna", "high", ""), (active.api_quick_model, active.api_quick_effort,
                                                          active.api_filing_model))
        self.assertEqual(2, helpers.status()["remaining_usd"])
        with redirect_stdout(StringIO()):
            self.assertEqual(0, cli.main(["helpers", "configure", "--enabled", "off"]))
        native = state.load_settings()
        self.assertFalse(native.api_active)
        self.assertIs(self.claude, router(native, self.claude, self.both).upkeep())
        self.assertEqual(2, helpers.status()["preferences"]["limit_usd"])

    def test_host_signal_is_local_and_inert_until_learning_enabled(self):
        self.assertEqual(0, cli.main(["note-prompt", "codex"]))
        self.assertFalse((self.home / "learner").exists())
        state.save_settings(self.settings)
        before = state.config_path().read_bytes()
        self.assertEqual(0, cli.main(["note-prompt", "codex"]))
        self.assertIs(self.codex, self.routes.upkeep())
        self.assertEqual(before, state.config_path().read_bytes())
        self.assertEqual(["prompt-codex-cli"], os.listdir(self.home / "learner"))
        self.assertFalse((self.home / "knowitall2.db").exists())

    def test_native_hooks_exclude_noninteractive_and_program_messages(self):
        state.save_settings(self.settings)
        self.enterContext(mock.patch.object(hooks, "_chat_background", return_value=""))
        self.enterContext(mock.patch.object(hooks, "_health_context", return_value=""))
        self.enterContext(mock.patch.object(hooks, "shows_hook_messages", return_value=True))
        for agent, log, interactive, background in (
                ("codex", "rollout-chat.jsonl", {"type": "session_meta", "payload": {"cwd": "/test"}},
                 {"type": "session_meta", "payload": {"cwd": "/test", "source": "exec"}}),
                ("claude-code", "chat.jsonl", {"cwd": "/test"}, {"cwd": "/test", "entrypoint": "sdk-cli"})):
            path = self.home / log
            payload = dict(prompt="user text", transcript_path=str(path))
            with mock.patch.object(engines, "note_prompt") as note:
                path.write_text(json.dumps(background))
                hooks.prompt_submit(json.dumps(payload), agent=agent)
                path.write_text(json.dumps(interactive))
                hooks.prompt_submit(json.dumps(dict(payload, turnOrigin="scheduled")), agent=agent)
                hooks.prompt_submit(json.dumps(dict(payload, prompt="<task-notification>done</task-notification>")),
                                    agent=agent)
                note.assert_not_called()
                hooks.prompt_submit(json.dumps(payload), agent=agent)
                note.assert_called_once_with(agent)
                note.side_effect = OSError("read only")
                hooks.prompt_submit(json.dumps(payload), agent=agent)  # still delivers the hook

    def test_status_and_dashboard_show_the_choice_without_switching_primary(self):
        self.prompt(CODEX)
        now = datetime.now(timezone.utc)
        with mock.patch.object(command, "_engine_path", return_value="installed"), \
                mock.patch.object(api, "engine_path", return_value="installed"):
            self.assertIn("Background upkeep on this computer: Codex", command._status(self.settings))
            rows = api._engines_view(self.settings, today=now, now=now)
        self.assertEqual([(True, False), (False, True)], [(row["primary"], row["upkeep"]) for row in rows])

    def test_one_worker_for_the_whole_turn_no_shared_calls_without_the_lease(self):
        self.prompt(CODEX)
        review = mock.Mock(return_value=command.MaintenanceReport())
        catalog = mock.Mock(return_value=command.CatalogReport())
        tag = mock.Mock(return_value=command.TagReport())
        rules = mock.Mock(return_value=command.RuleReport())
        fill = mock.Mock(return_value=command.AssetReport())
        with mock.patch.multiple(command, session_logs=lambda: [], share_quietly=lambda store: None,
                                 learn=mock.Mock(return_value=command.LearnReport()), maintain=review,
                                 run_catalog=catalog, tag_waiting_commands=tag, write_waiting_rules=rules,
                                 assets_due=lambda *a, **kw: True, fill_waiting_records=fill,
                                 renew_maintenance_turn=lambda: True), mock.patch("sys.stdout"):
            for ours in (False, True):
                with mock.patch.object(command, "maintenance_turn", return_value=nullcontext(ours)):
                    command._learn_once_now(self.settings, self.claude, sweep=True, override=False, engines=self.routes)
                if not ours:
                    self.assertTrue(review.call_args.kwargs["dry_run"])
                    catalog.assert_not_called()
                    review.reset_mock()
        self.assertIs(self.codex, review.call_args.kwargs["reviewer"].engine)
        self.assertEqual(self.settings.maintenance_calls_per_day, review.call_args.kwargs["budget"])
        self.assertIs(self.codex, catalog.call_args.kwargs["engine"])
        self.assertEqual(self.settings.catalog_calls_per_day, catalog.call_args.kwargs["budget"])
        self.assertEqual(2, fill.call_count)
        for call in [tag.call_args, rules.call_args, *fill.call_args_list]:
            self.assertIs(self.codex, call.args[1])
