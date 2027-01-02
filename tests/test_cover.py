"""Chats wait for their own agent's engine; the other agent asks before it learns them (the user, 2026-12-25)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import _support  # noqa: F401
import test_codex_learning as codex_fixtures
import test_learning as fixtures
import test_moments as moment_fixtures
from test_engines import Engine, settings
from knowitall2 import doctor, hooks
from knowitall2.cli import main
from knowitall2.learning import availability, cover, health, moments
from knowitall2.learning.command import record_learning_run
from knowitall2.learning.engines import CLAUDE, CODEX, Engines
from knowitall2.learning.extractor import ExtractionError
from knowitall2.learning.learner import ENGINE_WAIT, NOT_RECORDED, LearnReport, _finish, learn
from knowitall2.learning.state import (ENGINE_WAIT_SEEN, ENGINE_WAIT_TOTAL, LearnerSettings, _count_engine_wait,
                                       _without_engine_wait, save_settings)
from knowitall2.learning.transcripts import read_session
from knowitall2.paths import database_path
from knowitall2.store import Store

NOW = datetime.now(timezone.utc)


def pause(engine: str = CLAUDE, *, hours: float = 5, since: float = 0, category: str = "quota", **extra) -> None:
    """A pause of ``engine`` as ``availability.note`` writes it, begun ``since`` hours ago."""

    path = availability._path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    began = (NOW - timedelta(hours=since)).isoformat()
    data[engine] = {"reason": "usage limit", "category": category, "at": began, "since": began, "attempts": 1,
                    "retry_at": (NOW + timedelta(hours=hours)).isoformat(), "reset_source": "backend reset time",
                    **extra}
    path.write_text(json.dumps(data), encoding="utf-8")


def stored(engine: str = CLAUDE) -> dict:
    return json.loads(availability._path().read_text(encoding="utf-8")).get(engine, {})


class HomeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        global NOW
        NOW = datetime.now(timezone.utc)   # the whole suite can take longer than these tests' times allow for
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": temporary.name})
        environment.start()
        self.addCleanup(environment.stop)
        both = mock.patch.object(cover, "installed", return_value=True)
        both.start()
        self.addCleanup(both.stop)


class QuestionTests(HomeTestCase):
    def test_api_learning_never_offers_to_move_final_review(self):
        from knowitall2.learning.state import LearnerSettings, save_settings

        settings = LearnerSettings(enabled=True, api_quick_model="gpt-6-luna", api_limit_usd=1)
        save_settings(settings)
        pause(waiting=["a"])
        self.assertEqual("", cover.offer("codex", "chat-1"))
        self.assertIn("original agent", cover.answer(CLAUDE, "catch_up", by="app"))
        self.assertEqual(CLAUDE, cover.waits_for("claude-code", settings))

    def test_the_other_agent_is_given_the_question_and_the_paused_one_is_not(self) -> None:
        pause(waiting=["a", "b"])
        self.assertEqual("", cover.offer("claude-code", "chat-1"))
        text = cover.offer("codex", "chat-1")
        self.assertIn("Claude Code is out of usage until about", text)
        self.assertIn("2 chats wait", text)
        self.assertIn("OpenAI", text)
        self.assertIn("Never answer for them", text)

    def test_it_works_the_other_way_round(self) -> None:
        pause(CODEX, waiting=["a"])
        text = cover.offer("claude-code", "chat-1")
        self.assertIn("1 chat waits", text)
        self.assertIn("Anthropic", text)

    def test_nothing_is_asked_when_nothing_waits_or_the_user_answered(self) -> None:
        self.assertEqual("", cover.offer("codex", "c"))
        pause()
        self.assertEqual("", cover.offer("codex", "c"))
        for said in cover.ANSWERS:
            pause(waiting=["a"], answer=said)
            self.assertEqual("", cover.offer("codex", "c"))

    def test_a_short_pause_is_not_worth_a_question_until_it_lasts(self) -> None:
        pause(waiting=["a"], hours=0.5)
        self.assertEqual("", cover.offer("codex", "c"))
        pause(waiting=["a"], hours=0.25, category="availability")
        self.assertEqual("", cover.offer("codex", "c"))
        pause(waiting=["a"], hours=0.25, since=2, category="timeout", attempts=2)   # two timeouts hours apart
        self.assertEqual("", cover.offer("codex", "c"))
        pause(waiting=["a"], hours=0.25, since=2, category="availability", attempts=3)
        self.assertIn("cannot run now", cover.offer("codex", "c"))

    def test_at_most_two_chats_are_asked_hours_apart(self) -> None:
        pause(waiting=["a"], hours=48)
        self.assertTrue(cover.offer("codex", "one"))
        self.assertEqual("", cover.offer("codex", "one"))
        self.assertEqual("", cover.offer("codex", "two"))
        later = NOW + cover.ASK_AGAIN + timedelta(minutes=5)
        self.assertEqual("", cover.offer("codex", "one", now=later))
        self.assertTrue(cover.offer("codex", "two", now=later))
        self.assertEqual("", cover.offer("codex", "three", now=later + timedelta(hours=9)))

    def test_with_both_paused_there_is_nothing_to_offer(self) -> None:
        pause(CLAUDE, waiting=["a"])
        pause(CODEX, waiting=["b"])
        self.assertEqual("", cover.offer("codex", "c"))
        self.assertEqual("", cover.offer("claude-code", "c"))


class AnswerTests(HomeTestCase):
    def test_a_yes_lasts_through_repeated_failures_and_ends_with_the_first_call_that_works(self) -> None:
        pause(waiting=["a"])
        cover.answer(CLAUDE, "catch_up", by="codex")
        self.assertTrue(cover.covered(CLAUDE))
        availability.note(CLAUDE, ExtractionError("You've hit your limit", blocking=True, category="quota"))
        self.assertTrue(cover.covered(CLAUDE))
        self.assertEqual(["a"], stored()["waiting"])
        availability.clear(CLAUDE)
        self.assertFalse(cover.covered(CLAUDE))
        availability.note(CLAUDE, ExtractionError("You've hit your limit", blocking=True, category="quota"))
        self.assertFalse(cover.covered(CLAUDE))   # a later limit is a new question

    def test_an_answer_about_a_pause_long_over_does_not_carry_to_the_next(self) -> None:
        pause(waiting=["a"], since=60, hours=-30, answer="catch_up", category="quota")
        availability.note(CLAUDE, ExtractionError("You've hit your limit", blocking=True, category="quota"))
        self.assertNotIn("answer", stored())

    def test_a_yes_given_between_two_tries_is_kept_for_the_next_failure(self) -> None:
        pause(waiting=["a"], since=2, hours=-0.05, category="availability")
        self.assertIn("Codex learns", cover.answer(CLAUDE, "catch_up", by="codex"))
        availability.note(CLAUDE, ExtractionError("not logged in", blocking=True, category="availability"))
        self.assertTrue(cover.covered(CLAUDE))

    def test_a_yes_given_for_a_limit_whose_reset_passed_hours_ago_is_asked_again(self) -> None:
        for since_reset, kept in ((-0.5, True), (-3, False)):
            with self.subTest(since_reset=since_reset):
                pause(waiting=["a"], since=8, hours=since_reset, answer="catch_up")
                availability.note(CLAUDE, ExtractionError("limit", blocking=True, category="quota"))
                self.assertEqual(kept, cover.covered(CLAUDE))

    def test_a_told_limit_long_after_a_timeout_is_a_new_pause(self) -> None:
        limit = ExtractionError("You've hit your limit", blocking=True, category="quota",
                                retry_at=(NOW + timedelta(hours=3)).isoformat(), reset_source="backend reset_at")
        for since_retry, kept in ((-0.5, True), (-240, False)):
            pause(since=241, hours=since_retry, category="timeout", reset_source="transient probe interval", answer="catch_up")
            availability.note(CLAUDE, limit)
            self.assertEqual(kept, cover.covered(CLAUDE))
        self.assertLess(NOW - datetime.fromisoformat(stored()["since"]), timedelta(minutes=5))

    def test_two_old_failures_are_not_two_pauses(self) -> None:
        save_settings(LearnerSettings(enabled=True))
        for engine in (CLAUDE, CODEX):
            pause(engine, since=720, hours=-719, category="timeout", reset_source="transient probe interval")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(0, main(["learn", "--waiting-chats", "catch-up"]))
        self.assertIn("neither Claude Code nor Codex is paused", output.getvalue())

    def test_a_yes_for_a_pause_without_a_told_end_lasts_overnight(self) -> None:
        for category in ("availability", "timeout"):
            pause(waiting=["a"], since=12, hours=-10, category=category, reset_source="transient probe interval",
                  answer="catch_up")
            availability.note(CLAUDE, ExtractionError("not logged in", blocking=True, category=category))
            self.assertTrue(cover.covered(CLAUDE), category)

    def test_a_yes_the_other_engine_cannot_carry_out_is_not_confirmed(self) -> None:
        save_settings(LearnerSettings(enabled=True))
        pause(waiting=["a"])
        with mock.patch.object(hooks, "maybe_start_learner") as start:
            with mock.patch.object(cover, "installed", return_value=False):
                self.assertIn("Codex is not installed", hooks.answer_waiting(CLAUDE, "catch_up", by="cli"))
            pause(CODEX)
            self.assertIn("cannot run now either", hooks.answer_waiting(CLAUDE, "catch_up", by="cli"))
        start.assert_not_called()
        self.assertFalse(cover.covered(CLAUDE))

    def test_a_yes_while_learning_already_runs_says_when_it_starts(self) -> None:
        save_settings(LearnerSettings(enabled=True))
        pause(waiting=["a"])
        self.assertIn("with the next learning run", hooks.answer_waiting(CLAUDE, "catch_up", by="cli",
                                                                        start_learner=lambda **options: False))

    def test_a_wait_that_cannot_be_saved_starts_nothing(self) -> None:
        save_settings(LearnerSettings(enabled=True))
        pause(waiting=["a"], answer="catch_up")
        with mock.patch.object(cover, "_change", return_value=False), mock.patch.object(hooks, "maybe_start_learner") as start:
            for said in cover.ANSWERS:
                self.assertEqual(cover.NOT_SAVED, hooks.answer_waiting(CLAUDE, said, by="codex"))
        start.assert_not_called()

    def test_an_answer_that_cannot_be_saved_says_so(self) -> None:
        pause(waiting=["a"])
        with mock.patch.object(cover, "_change", return_value=False):
            self.assertIn("could not be saved", cover.answer(CLAUDE, "catch_up", by="codex"))

    def test_an_answer_without_a_pause_changes_nothing(self) -> None:
        self.assertIn("is not paused", cover.answer(CLAUDE, "catch_up", by="app"))
        self.assertFalse(cover.covered(CLAUDE))

    def test_a_yes_starts_learning_and_a_wait_does_not(self) -> None:
        save_settings(LearnerSettings(enabled=True))
        pause(waiting=["a"])
        started = []

        def start(**options) -> bool:
            started.append(options)
            return True

        self.assertIn("starts now", hooks.answer_waiting(CLAUDE, "catch_up", by="codex", start_learner=start))
        self.assertEqual([{"force": True}], started)
        hooks.answer_waiting(CLAUDE, "wait", by="codex", start_learner=start)
        self.assertEqual(1, len(started))
        self.assertFalse(cover.covered(CLAUDE))

    def test_the_command_line_passes_the_answer_on(self) -> None:
        save_settings(LearnerSettings(enabled=True))
        pause(waiting=["a"])
        with contextlib.redirect_stdout(io.StringIO()) as output, mock.patch.object(hooks, "maybe_start_learner"):
            self.assertEqual(0, main(["learn", "--waiting-chats", "catch-up"]))
        self.assertIn("Codex learns Claude Code's waiting chats", output.getvalue())
        self.assertTrue(cover.covered(CLAUDE))


class WarningTests(HomeTestCase):
    """Waiting as intended raises no alarm."""

    def test_a_sweep_keeps_a_chat_that_is_still_going_on_in_the_count(self) -> None:
        pause(waiting=["active", "learned"])
        cover.note_waiting(CLAUDE, ["quiet"], whole=True, active={"active", "never waited"})
        self.assertEqual(["active", "quiet"], stored()["waiting"])

    def test_whose_chats_wait_follows_the_routing(self) -> None:
        pause()
        self.assertEqual(CLAUDE, cover.waits_for("claude-code", LearnerSettings()))
        self.assertIsNone(cover.waits_for("codex", LearnerSettings()))
        self.assertEqual(CLAUDE, cover.waits_for("codex", LearnerSettings(route_by_source=False)))
        pause(answer="catch_up")
        self.assertIsNone(cover.waits_for("claude-code", LearnerSettings()))

    def test_tidying_up_that_waits_for_its_engine_is_no_missing_check(self) -> None:
        save_settings(LearnerSettings(enabled=True))
        folder = availability._path().parent
        (folder / "health").mkdir(parents=True, exist_ok=True)
        (folder / "last-start").write_text((NOW - timedelta(hours=2)).isoformat(), encoding="utf-8")
        (folder / "health" / "maintenance.json").write_text(json.dumps(
            {"at": (NOW - timedelta(days=4)).isoformat(), "ready": 3, "issue": None}), encoding="utf-8")
        self.assertIsNotNone(health._maintenance_notice(NOW)[0])
        pause(since=60, category="availability")
        self.assertEqual((None, None), health._maintenance_notice(NOW))
        self.assertTrue(doctor._maintenance_check().ok)
        # Signed out for good, with every try renewing the pause: the user hears of it, and what to do.
        for since, category in ((80, "availability"), (24 * 9, "quota")):
            pause(since=since, category=category)
            said = health._maintenance_notice(NOW)[0].text
            self.assertIn("tidy-up is waiting for Claude Code", said)
        # A weekly limit passes by itself.
        pause(since=24 * 6, category="quota")
        self.assertEqual((None, None), health._maintenance_notice(NOW))

    def test_doctor_names_a_main_engine_that_stays_out(self) -> None:
        save_settings(LearnerSettings(enabled=True))
        Store.open(database_path()).close()
        pause(since=60, category="availability")
        self.assertTrue(doctor._maintenance_check().ok)
        pause(since=80, category="availability")
        check = doctor._maintenance_check()
        self.assertFalse(check.ok)
        self.assertIn("Claude Code", check.detail)

    def test_with_only_codex_installed_codex_is_the_one_waited_for(self) -> None:
        pause(CODEX, since=60, category="availability")
        chosen = LearnerSettings(enabled=True)   # its main engine is still set to Claude Code
        self.assertIsNone(cover.upkeep_out(chosen))
        self.assertIsNone(cover.waits_for("claude-code", chosen))
        with mock.patch.object(cover, "installed", side_effect=lambda engine: engine == CODEX):
            self.assertEqual("Codex", cover.upkeep_out(chosen)["name"])
            self.assertEqual(CODEX, cover.waits_for("claude-code", chosen))
            pause(CODEX, waiting=["a"])
            self.assertEqual("", cover.offer("claude-code", "chat-1"))   # it could not learn them
            availability.clear(CODEX)
            pause(CLAUDE, since=200, category="availability")   # signed out, then removed: Codex does the work now
            self.assertIsNone(cover.upkeep_out(chosen))

    def test_upkeep_warnings_follow_activity_without_suggesting_settings_changes(self) -> None:
        from knowitall2.learning.engines import note_prompt

        chosen = LearnerSettings(enabled=True)
        save_settings(chosen)
        Store.open(database_path()).close()
        pause(CLAUDE, since=80, category="availability")
        note_prompt("codex")
        self.assertIsNone(cover.upkeep_out(chosen))
        self.assertNotIn("Claude Code", doctor._maintenance_check().detail)
        pause(CODEX, since=81, category="availability")
        self.assertIn("waits for Codex", doctor._maintenance_check().detail)
        self.assertNotIn("choose", cover.upkeep_help(cover.upkeep_out(chosen)))
        note_prompt("claude-code")
        availability.clear(CLAUDE)
        self.assertIsNone(cover.upkeep_out(chosen))

    def test_a_run_that_only_waited_is_not_said_to_wait_for_its_budget(self) -> None:
        store = Store.open(database_path())
        self.addCleanup(store.close)
        report = LearnReport(deferred=2, waiting={CLAUDE: {"a", "b"}})
        record_learning_run(store, "r-1", report, None, engine=Engine(CLAUDE), seconds=1.0)
        [event] = store.events(kinds=("learning",))
        self.assertEqual("waiting for agent", event["outcome"])
        self.assertIn("2 chat(s) wait until Claude Code is back", event["summary"])


class WaitingRunTests(unittest.TestCase):
    """A Claude Code chat and a Codex chat, with Claude Code out of usage."""

    def setUp(self) -> None:
        self.fixture = t = fixtures.TwoPassTests()
        t.setUp()
        self.addCleanup(t.tearDown)
        t.sample_log().write(t.log_path)
        self.codex_log = t.root / "codex" / "sessions" / "2026" / "09" / "28" / (
            f"rollout-2026-09-28T10-00-00-{codex_fixtures.SESSION}.jsonl")
        codex_fixtures.RolloutBuilder(t.project).user("Please check the router.").command(
            "ssh root@10.20.30.1 cat /etc/openwrt_release", "DISTRIB_RELEASE='23.05.3'").agent(
            "The router runs OpenWrt 23.05.3.").write(self.codex_log)

    def run_both(self, *, covered: bool, out: bool = True, quick: bool = True):
        t = self.fixture
        claude, codex = Engine(CLAUDE, [[], []]), Engine(CODEX, [[], []], model="gpt-test")
        engines = Engines(settings(), claude, build=lambda name, *_: {CLAUDE: claude, CODEX: codex}[name],
                          paused=lambda name: {"retry_at": "later"} if out and name == CLAUDE else None,
                          covered=lambda name: covered)
        with mock.patch("knowitall2.learning.learner.read_session", side_effect=read_session) as read:
            report = learn(logs=[t.log_path, self.codex_log], state=t.state, settings=t.settings,
                           memory_factory=lambda: t.memory, extractor=claude, dry_run=False, quick=quick,
                           right_away=quick, engines=engines)
        return report, claude, codex, [call.args[0] for call in read.call_args_list]

    def test_the_chat_waits_and_the_other_agents_chat_is_learned(self) -> None:
        report, claude, codex, read = self.run_both(covered=False)
        self.assertEqual({CLAUDE: {fixtures.SESSION}}, report.waiting)
        self.assertEqual(([], [codex_fixtures.SESSION]), (claude.sessions(), codex.sessions()))
        self.assertIn(self.fixture.log_path, read)      # once, for the user's word not to record it
        report, _claude, _codex, read = self.run_both(covered=False)
        self.assertNotIn(self.fixture.log_path, read)   # not on every run
        self.assertEqual({CLAUDE: {fixtures.SESSION}}, report.waiting)
        report, claude, _codex, _read = self.run_both(covered=False, out=False)
        self.assertEqual([fixtures.SESSION], claude.sessions())
        self.assertNotIn(ENGINE_WAIT, self.fixture.state.entry(self.fixture.log_path))

    def test_a_chat_not_to_be_recorded_is_left_out_while_its_engine_is_out(self) -> None:
        t = self.fixture
        t.sample_log().user("Please do not record this chat.").write(t.log_path)
        report, claude, codex, _read = self.run_both(covered=False)
        self.assertEqual((1, {}), (report.not_recorded, report.waiting))
        self.assertTrue(t.state.entry(t.log_path).get(NOT_RECORDED))
        self.assertEqual([], claude.sessions())

    def test_a_chat_that_waited_longer_than_two_weeks_is_learned_not_set_aside(self) -> None:
        log = self.fixture.log_path

        def quiet_for(days: float) -> None:
            at = time.time() - days * 86400
            os.utime(log, (at, at))

        quiet_for(13)
        with mock.patch("knowitall2.learning.transcripts.session_activity",
                        side_effect=lambda path, *, modified, now=None: modified):
            self.assertEqual({CLAUDE: {fixtures.SESSION}}, self.run_both(covered=False, quick=False)[0].waiting)
            quiet_for(20)
            report = self.run_both(covered=False, quick=False)[0]
            self.assertEqual((0, {CLAUDE: {fixtures.SESSION}}), (report.set_aside, report.waiting))
            report = self.run_both(covered=False, out=False, quick=False)[0]
        self.assertEqual(0, report.set_aside)
        self.assertEqual([fixtures.SESSION], [ready.session_id for ready in report.ready if ready.log == log])
        self.assertGreater(report.engines[CLAUDE], 0)

    def test_a_chat_covered_as_its_engine_is_not_installed_waits_for_the_other_one(self) -> None:
        t = self.fixture
        codex = Engine(CODEX, [[], []], model="gpt-test")
        engines = Engines(settings(), codex, build=lambda name, *_: codex if name == CODEX else None,
                          paused=lambda name: {"retry_at": "later"} if name == CODEX else None, covered=lambda name: False)
        report = learn(logs=[t.log_path], state=t.state, settings=t.settings, memory_factory=lambda: t.memory,
                       extractor=codex, dry_run=False, quick=True, right_away=True, engines=engines)
        self.assertEqual({CODEX: {fixtures.SESSION}}, report.waiting)
        self.assertIn(ENGINE_WAIT, t.state.entry(t.log_path))

    def test_when_no_engine_is_left_the_chats_the_run_did_not_come_to_wait_too(self) -> None:
        t = self.fixture
        quota = ExtractionError("You've hit your weekly limit", blocking=True, category="quota")
        second = t.log_path.with_name("22222222-2222-3333-4444-555555555555.jsonl")
        second.write_bytes(t.log_path.read_bytes().replace(fixtures.SESSION.encode(), second.stem.encode()))
        for age, log in ((3, t.log_path), (2, second)):
            os.utime(log, (time.time() - age * 86400,) * 2)
        claude = Engine(CLAUDE, finals=[quota])
        engines = Engines(settings(), claude, build=lambda name, *_: claude if name == CLAUDE else None,
                          paused=lambda name: None, covered=lambda name: False)
        with mock.patch("knowitall2.learning.transcripts.session_activity",
                        side_effect=lambda path, *, modified, now=None: modified):
            report = learn(logs=[t.log_path, second], state=t.state, settings=t.settings, memory_factory=lambda: t.memory,
                           extractor=claude, dry_run=False, engines=engines)
        self.assertIsNotNone(report.blocked)
        self.assertEqual({CLAUDE: {fixtures.SESSION, second.stem}}, report.waiting)

    def test_a_chat_still_going_on_is_noted_with_no_call_left(self) -> None:
        t = self.fixture
        os.utime(t.log_path)
        t.settings.max_calls_per_day = 0
        self.assertIn(fixtures.SESSION, self.run_both(covered=False, quick=False)[0].still_active)

    def test_time_an_engine_was_out_does_not_count_as_falling_behind(self) -> None:
        t = self.fixture
        self.codex_log.unlink()
        os.utime(t.log_path, (time.time() - 5 * 86400,) * 2)
        t.state.entry(t.log_path)
        quiet = {"quiet_before": time.time() - 3600}
        with mock.patch("knowitall2.learning.transcripts.session_activity",
                        side_effect=lambda path, *, modified, now=None: modified):
            self.assertLess(t.state.backlog(**quiet)["oldest"], time.time() - 4 * 86400)
            entry = t.state.entry(t.log_path)

            def sweep(*, out: bool) -> dict:
                return t.state.backlog(**quiet, remember_waiting=True, engine_waits=lambda agent: out)

            # One short pause hides nothing of a delay that is learning's own.
            for _day in range(3):
                sweep(out=True)
                self.assertLess(sweep(out=False)["oldest"], time.time() - 4 * 86400)
            # The engine out for four of the five days, seen by one sweep after another, is not counted.
            sweep(out=True)
            entry[ENGINE_WAIT_SEEN] -= 4 * 86400
            sweep(out=True)
            for _again in range(2):
                back = sweep(out=False)
                self.assertEqual(1, back["waiting"])
                self.assertAlmostEqual(time.time() - 86400, back["oldest"], delta=60)

    def test_the_time_out_is_kept_until_the_whole_chat_is_learned(self) -> None:
        entry = {"final_waiting_since": 5.0, ENGINE_WAIT: 9, ENGINE_WAIT_SEEN: 7.0, ENGINE_WAIT_TOTAL: 3.0}
        for options in ({}, {"settled": True}):   # a quick pass; one slice of the final pass
            _finish(entry, "s", 10, NOW, **options)
            self.assertEqual((3.0, 5.0), (entry[ENGINE_WAIT_TOTAL], entry["final_waiting_since"]))
            self.assertNotIn(ENGINE_WAIT, entry)
        _finish(entry, "s", 20, NOW, settled=True, complete=True)
        self.assertFalse({ENGINE_WAIT_SEEN, ENGINE_WAIT_TOTAL, "final_waiting_since"} & set(entry))

    def test_only_the_time_out_after_the_users_last_message_counts(self) -> None:
        day, now = 86400, time.time()
        entry = {ENGINE_WAIT_SEEN: now - 5 * day, ENGINE_WAIT_TOTAL: 6.0 * day}
        _count_engine_wait(entry, out=True, quiet_since=now - 4 * day)   # written in again four days ago
        self.assertAlmostEqual(4 * day, entry[ENGINE_WAIT_TOTAL], delta=60)
        entry = {ENGINE_WAIT_SEEN: now - 5 * day, ENGINE_WAIT_TOTAL: 6.0 * day}
        self.assertTrue(_count_engine_wait(entry, out=False, quiet_since=now - 4 * day))
        self.assertEqual({}, entry)
        # One that already waited for its final pass keeps its age, and so the time that does not count.
        entry = {ENGINE_WAIT_SEEN: now - 5 * day, ENGINE_WAIT_TOTAL: 6.0 * day, "final_waiting_since": now - 12 * day}
        _count_engine_wait(entry, out=True, quiet_since=now - 4 * day)
        self.assertAlmostEqual(11 * day, entry[ENGINE_WAIT_TOTAL], delta=60)
        self.assertLessEqual(_without_engine_wait({ENGINE_WAIT_TOTAL: 9 * day}, now - day), time.time())

    def test_a_chat_already_too_old_when_first_seen_is_still_set_aside(self) -> None:
        at = time.time() - 20 * 86400
        os.utime(self.fixture.log_path, (at, at))
        with mock.patch("knowitall2.learning.transcripts.session_activity",
                        side_effect=lambda path, *, modified, now=None: modified):
            report = self.run_both(covered=False, quick=False)[0]
        self.assertEqual((1, {}), (report.set_aside, report.waiting))

    def test_the_backlog_counts_waiting_for_an_engine_apart(self) -> None:
        t = self.fixture
        self.run_both(covered=False)
        self.codex_log.unlink()
        found = t.state.backlog(quiet_before=time.time() + 60, engine_waits=lambda agent: agent == "claude-code")
        self.assertEqual((0, None, 1), (found["waiting"], found["oldest"], found["engine_wait"]))
        self.assertEqual(1, t.state.backlog(quiet_before=time.time() + 60)["waiting"])

    def test_with_the_users_yes_the_other_engine_learns_both(self) -> None:
        report, claude, codex, _read = self.run_both(covered=True)
        self.assertEqual({}, report.waiting)
        self.assertEqual([], claude.sessions())
        self.assertEqual({fixtures.SESSION, codex_fixtures.SESSION}, set(codex.sessions()))


class RepairTests(HomeTestCase):
    def test_a_history_repair_runs_on_the_chats_own_engine_or_waits(self) -> None:
        import argparse
        from knowitall2.learning import history

        plan = Path(os.environ["KNOWITALL2_HOME"]) / "plan.json"
        plan.parent.mkdir(parents=True, exist_ok=True)
        plan.write_text(json.dumps({"source": {"path": f"C:/x/rollout-1-{codex_fixtures.SESSION}.jsonl"}}), encoding="utf-8")
        arguments = argparse.Namespace(history_plan=None, repair_history=plan)
        claude, codex = Engine(CLAUDE), Engine(CODEX, model="gpt-test")
        with mock.patch("knowitall2.learning.command.primary_engine", return_value=claude), \
                mock.patch("knowitall2.learning.engines._build", side_effect=lambda name, *_: {CLAUDE: claude, CODEX: codex}[name]), \
                mock.patch.object(Engines, "eligible", return_value=(True, "")), \
                mock.patch.object(history, "execute", return_value={"calls": 0}) as execute:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, history.run(arguments))
            self.assertIs(codex, execute.call_args.args[3])
            pause(CODEX)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(1, history.run(arguments))
            self.assertIn("Codex paused until", output.getvalue())
            self.assertEqual(1, execute.call_count)


class RequestTests(moment_fixtures.MomentTestCase):
    def setUp(self) -> None:
        super().setUp()
        both = mock.patch.object(cover, "installed", return_value=True)
        both.start()
        self.addCleanup(both.stop)

    def test_no_commit_or_request_promises_learning_while_the_engine_is_out(self) -> None:
        self.learning_on()
        self.log().write(self.log_path, idle=False)
        pause()
        self.assertNotIn("is learning from this session", json.dumps(self.stop()))
        self.assertEqual([{"requests": True}], self.started)   # the run still notes that the chat waits
        said = hooks.request_now(cwd=self.project, agent="claude-code", reason="asked", start_learner=self.start_learner)
        self.assertIn("will learn from this session later: Claude Code is out of usage", said)
        self.assertTrue(cover.already_told(CLAUDE))

    def test_a_commit_while_the_agent_is_paused_says_once_that_the_chat_waits(self) -> None:
        self.learning_on()
        self.log().write(self.log_path, idle=False)
        pause()
        claude, codex = Engine(CLAUDE, [[]]), Engine(CODEX, [[]], model="gpt-test")
        for _ in range(2):
            moments.request(transcript=str(self.log_path), session_id=None, agent="claude-code",
                            cwd=str(self.project), reason="asked")
            with contextlib.redirect_stdout(io.StringIO()), \
                    mock.patch("knowitall2.learning.command.build_engine",
                               side_effect=lambda name, *_, **__: {CLAUDE: claude, CODEX: codex}[name]):
                main(["learn", "--requests"])
        self.assertEqual(([], []), (claude.sessions(), codex.sessions()))
        [entry] = moments.news()
        self.assertEqual("waiting", entry["status"])
        self.assertIn("Claude Code is out of usage", moments.describe(entry))
        self.assertEqual(1, cover.waiting(CLAUDE))
        self.assertEqual([], moments.pending_requests())

    def test_the_question_reaches_a_chat_a_person_has_with_the_other_agent(self) -> None:
        self.learning_on()
        self.log().write(self.log_path, idle=False)
        pause(CODEX, waiting=["a"])
        said = hooks.prompt_submit(self.payload(prompt="Carry on"), agent="claude-code")
        self.assertIn("one question for the user", said)
        again = hooks.prompt_submit(self.payload(prompt="And then?"), agent="claude-code")
        self.assertNotIn("one question for the user", again or "")


if __name__ == "__main__":
    unittest.main()
