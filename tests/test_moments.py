import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from _support import make_repository
from test_learning import SESSION, FakeExtractor, LogBuilder, text

from knowitall2 import hooks
from knowitall2.cli import main
from knowitall2.learning import health, moments
from knowitall2.learning.cataloguer import CatalogReport
from knowitall2.learning.learner import LearnReport
from knowitall2.learning.state import LearnerSettings, LearnerState, save_settings
from knowitall2.learning.transcripts import read_session
from knowitall2.memory import Memory
from knowitall2.paths import database_path
from knowitall2.store import Store

COMMIT_OUTPUT = "[main 1a2b3c4] Fix the router DNS settings\n 1 file changed, 2 insertions(+)"


class MomentTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.project = make_repository(self.root / "work" / "homelab", "https://gitlab.example.com/me/homelab.git")
        self.environment = mock.patch.dict(os.environ, {
            "KNOWITALL2_HOME": str(self.root / "data"), "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
            "CODEX_HOME": str(self.root / "codex"),
        })
        self.environment.start()
        self.log_path = self.root / "claude" / "projects" / "C--work-homelab" / f"{SESSION}.jsonl"
        self.started: list[dict] = []

    def tearDown(self) -> None:
        self.environment.stop()
        self.temporary.cleanup()

    def learning_on(self) -> None:
        save_settings(LearnerSettings(enabled=True))

    def log(self, *, commit: bool = True) -> LogBuilder:
        builder = LogBuilder(self.project).user("Please fix DNS on the router; the router is at 10.20.30.1.")
        builder.tool("t1", "PowerShell", {"command": "ssh root@10.20.30.1 cat /etc/openwrt_release"},
                     "DISTRIB_RELEASE='23.05.3'")
        if commit:
            builder.tool("t2", "Bash", {"command": 'git commit -m "Fix the router DNS settings"'}, COMMIT_OUTPUT)
        return builder.assistant(text("DNS is fixed and committed."))

    def payload(self, **extra) -> str:
        return json.dumps({"session_id": SESSION, "transcript_path": str(self.log_path), "cwd": str(self.project),
                           **extra})

    def start_learner(self, **options) -> None:
        self.started.append(options)

    def stop(self) -> dict:
        output = hooks.stop(self.payload(hook_event_name="Stop"), agent="claude-code", start_learner=self.start_learner)
        return json.loads(output) if output else {}


class CommitTests(MomentTestCase):
    def test_finds_each_commit_once_and_leaves_a_partial_line_for_later(self) -> None:
        later = LogBuilder(self.project).tool("t9", "Bash", {"command": "git commit -am 'Second'"},
                                              "[main 9f8e7d6] Second")
        tail = "".join(json.dumps(record) + "\n" for record in later.records)
        # The command's record is still being written when the first look happens.
        self.log().write(self.log_path, idle=False, partial_tail=tail[:20])
        self.assertEqual(["1a2b3c4"], moments.commits_since_last_look(self.log_path))
        self.assertEqual([], moments.commits_since_last_look(self.log_path))
        with self.log_path.open("a", encoding="utf-8") as stream:
            stream.write(tail[20:])
        self.assertEqual(["9f8e7d6"], moments.commits_since_last_look(self.log_path))

    def test_a_look_cut_short_at_a_long_log_is_not_tried_again(self) -> None:
        # A hook stopped while it reads a long log (the agent's time limit) would otherwise read it again every turn.
        self.log().write(self.log_path, idle=False)
        size = self.log_path.stat().st_size
        with mock.patch.object(moments, "LOOK_AHEAD_BYTES", 100), \
                mock.patch("knowitall2.learning.transcripts.read_session", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                moments.commits_since_last_look(self.log_path)
        with mock.patch("knowitall2.learning.transcripts.read_session",
                        wraps=read_session) as reading:
            self.assertEqual([], moments.commits_since_last_look(self.log_path))
        self.assertEqual(size, reading.call_args.kwargs["start"])

    def test_the_first_look_skips_what_was_already_learned(self) -> None:
        self.log().write(self.log_path, idle=False)
        size = self.log_path.stat().st_size
        self.assertEqual([], moments.commits_since_last_look(self.log_path, first_look_from=lambda: size))

    def test_counts_commands_that_commit_and_not_text_that_quotes_them(self) -> None:
        for tool, command, output, expected in (
            ("Bash", "git commit -m 'First'", "[master (root-commit) abcdef1] First", ["abcdef1"]),
            ("Bash", "git -C \"C:/work/my repo\" commit -m x", "[detached HEAD 1234567] Try", ["1234567"]),
            ("PowerShell", "git add . ; git commit -q -m 'Quiet'", "", [""]),
            ("Bash", "git commit -q -m x && git push", "   30e5e0b..b01f920  HEAD -> codex/work", [""]),
            ("Bash", "git cherry-pick 89abcde", "[codex/moment-learning 89abcde] Work", ["89abcde"]),
            ("Bash", "git commit -m x", "On branch main\nnothing to commit, working tree clean", []),
            ("Bash", "git commit -m x", "Exit code 1\nerror: pathspec 'x' did not match", []),
            ("Bash", "git commit --dry-run", "Changes to be committed:", []),
            ("Bash", "git log --oneline", "abcdef1 First\n1234567 Second", []),
            ("Bash", "grep -n commit moments.py", "12: # ``[main 1a2b3c4] Subject``", []),
            ("Write", "git commit -m x", "[main 1a2b3c4] Subject", []),
        ):
            with self.subTest(command=command, output=output):
                path = self.root / f"{abs(hash((tool, command, output)))}.jsonl"
                LogBuilder(self.project).tool("t1", tool, {"command": command}, output).write(path, idle=False)
                self.assertEqual(expected, moments.commits_since_last_look(path))

    def test_reads_codex_commands(self) -> None:
        log = self.root / "codex" / "sessions" / "2026" / "09" / "29" / f"rollout-2026-09-29T10-00-00-{SESSION}.jsonl"
        log.parent.mkdir(parents=True)
        records = [
            {"type": "session_meta", "payload": {"id": SESSION, "cwd": str(self.project), "source": "cli"}},
            {"type": "event_msg", "payload": {"type": "item_completed", "item": {
                "type": "CommandExecution", "command": ["pwsh", "-Command", "git commit -m 'Fix'"], "exit_code": 0,
                "aggregated_output": "[codex/work be9f9d5] Fix\n 1 file changed"}}},
            {"type": "event_msg", "payload": {"type": "item_completed", "item": {
                "type": "CommandExecution", "command": ["pwsh", "-Command", "git commit -m 'Again'"], "exit_code": 1,
                "aggregated_output": "nothing to commit"}}},
        ]
        log.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        self.assertEqual(["be9f9d5"], moments.commits_since_last_look(log))


class StopHookTests(MomentTestCase):
    def test_a_commit_starts_learning_right_away_and_says_so(self) -> None:
        self.learning_on()
        self.log().write(self.log_path, idle=False)
        message = self.stop()["systemMessage"]
        self.assertIn("KnowItAll2 is learning from this session (after your commit 1a2b3c4)", message)
        self.assertEqual([{"requests": True}], self.started)
        [request] = moments.pending_requests()
        self.assertEqual(("commit", "1a2b3c4", str(self.log_path)),
                         (request["reason"], request["detail"], request["transcript"]))
        # The next turn has nothing new: no message, no second request.
        self.assertEqual({}, self.stop())
        self.assertEqual(1, len(moments.pending_requests()))

    def test_does_nothing_while_learning_is_off(self) -> None:
        self.log().write(self.log_path, idle=False)
        self.assertEqual({}, self.stop())
        self.assertEqual([], self.started)
        self.assertEqual([], moments.pending_requests())

    def test_a_turn_without_a_commit_starts_nothing(self) -> None:
        self.learning_on()
        self.log(commit=False).write(self.log_path, idle=False)
        self.assertEqual({}, self.stop())
        self.assertEqual([], self.started)

    def test_shows_what_was_learned_once(self) -> None:
        self.learning_on()
        self.log(commit=False).write(self.log_path, idle=False)
        moments.add_news({
            "reason": "commit", "detail": "1a2b3c4", "status": "done",
            "sessions": moments.session_keys(str(self.log_path), SESSION), "folders": [str(self.project)],
            "saved": [{"id": "k-1", "text": "The homelab router runs OpenWrt 23.05.3."},
                      {"id": "k-2", "text": "dnsmasq needs a restart after editing /etc/config/dhcp."}],
            "updated": [], "already_known": 1, "turned_down": [{"text": "x", "reason": "evidence not in the session"}],
        })
        message = self.stop()["systemMessage"]
        # One line, and never a question: it comes after each commit (the user, 2026-10-11).
        self.assertEqual("KnowItAll2 learned 2 things from this session (after your commit 1a2b3c4): The homelab "
                         "router runs OpenWrt 23.05.3; dnsmasq needs a restart after editing /etc/config/dhcp.", message)
        self.assertEqual({}, self.stop())

    def test_the_news_of_an_ended_session_is_shown_by_the_next_one_in_the_same_folder(self) -> None:
        self.learning_on()
        moments.add_news({"reason": "session end", "status": "done", "sessions": ["t-other"],
                          "folders": [str(self.project)], "saved": [{"id": "k-3", "text": "A lesson."}]})
        start = json.loads(hooks.session_start(self.payload(), start_learner=lambda: None))
        self.assertIn("KnowItAll2 learned 1 thing from your last session here (when the session ended)",
                      start["systemMessage"])
        other = self.root / "other.jsonl"
        output = hooks.stop(json.dumps({"transcript_path": str(other), "cwd": str(self.project)}),
                            start_learner=self.start_learner)
        self.assertEqual("", output)

    def test_a_limit_says_how_to_learn_anyway(self) -> None:
        entry = {"reason": "commit", "detail": "1a2b3c4", "status": "limit", "limit": 60}
        self.assertEqual(
            "KnowItAll2 has not learned from this session yet: today's limit of 60 learning calls is used up. "
            "To learn it now, open KnowItAll2, then Learning, then Learn anyway.", moments.describe(entry))


class SilentAppTests(MomentTestCase):
    """The Claude desktop app receives hook messages but does not show them: the agent passes the news on."""

    def setUp(self) -> None:
        super().setUp()
        self.learning_on()
        self.desktop = mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"})
        self.desktop.start()
        self.addCleanup(self.desktop.stop)
        self.log(commit=False).write(self.log_path, idle=False)
        moments.add_news({"reason": "commit", "detail": "1a2b3c4", "status": "done",
                          "sessions": moments.session_keys(str(self.log_path), SESSION),
                          "folders": [str(self.project)],
                          "saved": [{"id": "k-1", "text": "The homelab router runs OpenWrt 23.05.3."}]})

    def prompt(self) -> dict:
        output = hooks.prompt_submit(self.payload(hook_event_name="UserPromptSubmit", prompt="next"))
        return json.loads(output) if output else {}

    def test_the_news_goes_to_the_agent_with_the_users_next_message_once(self) -> None:
        self.assertEqual({}, self.stop())  # no message the app would drop, and the news is kept
        context = self.prompt()["hookSpecificOutput"]
        self.assertEqual("UserPromptSubmit", context["hookEventName"])
        self.assertTrue(context["additionalContext"].startswith(hooks.RELAY))
        self.assertIn("KnowItAll2 learned 1 thing from this session (after your commit 1a2b3c4)",
                      context["additionalContext"])
        self.assertEqual({}, self.prompt())

    def test_learning_news_is_passed_on_once_a_chat_and_later_only_shown_as_a_notice(self) -> None:
        # 2026-10-12 review: "KnowItAll2 learned N things" after each commit was passed on to the user every time,
        # opening most replies (42 of 58), and each relay could set off a pointer. Held to once a chat.
        self.assertIn(hooks.RELAY, self.prompt()["hookSpecificOutput"]["additionalContext"])
        moments.add_news({"reason": "commit", "detail": "5e6f7a8", "status": "done", "folders": [str(self.project)],
                          "sessions": moments.session_keys(str(self.log_path), SESSION),
                          "saved": [{"id": "k-3", "text": "The homelab switch is sw01."}]})
        later = self.prompt()
        self.assertNotIn(hooks.RELAY, later.get("hookSpecificOutput", {}).get("additionalContext", ""))
        self.assertIn("KnowItAll2 learned 1 thing from this session (after your commit 5e6f7a8)",
                      later["systemMessage"])
        self.assertEqual({}, self.prompt())
        moments.add_news({"reason": "commit", "status": "limit", "limit": 60, "folders": [str(self.project)],
                          "sessions": moments.session_keys(str(self.log_path), SESSION)})
        needs_the_user = self.prompt()["hookSpecificOutput"]["additionalContext"]
        self.assertIn(hooks.RELAY, needs_the_user)  # what the user must act on is still passed on
        self.assertIn("has not learned from this session yet", needs_the_user)

    def test_a_compacted_chat_that_passed_on_its_news_does_not_pass_it_on_again(self) -> None:
        self.prompt()
        moments.add_news({"reason": "commit", "detail": "5e6f7a8", "status": "done", "folders": [str(self.project)],
                          "sessions": moments.session_keys(str(self.log_path), SESSION),
                          "saved": [{"id": "k-3", "text": "The homelab switch is sw01."}]})
        output = json.loads(hooks.session_start(self.payload(source="compact"), start_learner=lambda: None))
        self.assertNotIn(hooks.RELAY, output["hookSpecificOutput"]["additionalContext"])
        self.assertIn("after your commit 5e6f7a8", output["systemMessage"])

    def test_news_that_could_not_be_passed_on_is_still_passed_on_later(self) -> None:
        class Broken(io.StringIO):
            def write(self, text):
                raise OSError("the pipe is closed")

        with mock.patch("sys.stdout", Broken()):
            self.assertEqual(0, hooks.main(["claude-code", "prompt-submit"],
                                           stdin=self.payload(hook_event_name="UserPromptSubmit", prompt="next")))
        self.assertIn(hooks.RELAY, self.prompt()["hookSpecificOutput"]["additionalContext"])

    def test_waiting_for_the_limit_is_told_once_however_many_commits_hit_it(self) -> None:
        moments.mark_shown(moments.news(), transcript=str(self.log_path), session_id=SESSION)
        for _ in range(2):
            moments.add_news({"reason": "commit", "status": "limit", "limit": 60, "folders": [str(self.project)],
                              "sessions": moments.session_keys(str(self.log_path), SESSION)})
        context = self.prompt()["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(1, context.count("has not learned from this session yet"))
        self.assertIn("only in a collapsed notice", context)

    def test_learning_in_progress_is_mentioned_once(self) -> None:
        moments.mark_shown(moments.news(), transcript=str(self.log_path), session_id=SESSION)
        moments.set_now({"since": "2026-09-29T12:00:00Z", "doing": "learning from a session", "reason": "commit",
                         "detail": "9f8e7d6", "folder": str(self.project)})
        with mock.patch("knowitall2.learning.state.RunLock.busy", return_value=True):
            first = self.prompt()["hookSpecificOutput"]["additionalContext"]
            self.assertIn("KnowItAll2 is learning from this session (after your commit 9f8e7d6)", first)
            self.assertEqual({}, self.prompt())

    def test_a_new_session_hears_it_at_the_start(self) -> None:
        moments.add_news({"reason": "session end", "status": "done", "sessions": ["t-other"],
                          "folders": [str(self.project)], "saved": [{"id": "k-2", "text": "A lesson."}]})
        output = json.loads(hooks.session_start(json.dumps({"session_id": "new", "cwd": str(self.project),
                                                            "transcript_path": str(self.root / "new.jsonl")}),
                                                start_learner=lambda: None))
        self.assertNotIn("systemMessage", output)
        self.assertIn(hooks.RELAY, output["hookSpecificOutput"]["additionalContext"])

    def test_apps_that_show_messages_get_none_through_the_agent(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}):
            self.assertEqual({}, self.prompt())
            self.assertIn("systemMessage", self.stop())
        codex = hooks.prompt_submit(self.payload(), agent="codex")
        self.assertEqual("", codex)

    def test_the_session_log_names_the_app_when_the_environment_does_not(self) -> None:
        os.environ.pop("CLAUDE_CODE_ENTRYPOINT")
        with self.log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "attachment", "entrypoint": "claude-desktop"}) + "\n")
        self.assertFalse(hooks.shows_hook_messages(json.loads(self.payload()), "claude-code"))


class HealthNoticeTests(MomentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.learning_on()
        self.now = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=1)

    def observe(self, *, ready=17, pressure=True, blocked=False, worked=True, at=None):
        health.observe_maintenance(now=at or self.now, ready=ready, budget_left=0, pressure=pressure,
                                   blocked=blocked, worked=worked, growing_at_cap=pressure)

    def prompt(self, agent="codex", **extra):
        raw = hooks.prompt_submit(self.payload(prompt="continue the task", **extra), agent=agent)
        return json.loads(raw).get("hookSpecificOutput", {}).get("additionalContext", "") if raw else ""

    def test_both_clients_get_action_context_without_repeating_an_incident(self) -> None:
        for agent in ("codex", "claude-code"):
            with self.subTest(agent=agent):
                self.now += timedelta(seconds=1)
                self.observe()
                self.assertNotIn("maintenance is falling behind", json.dumps(self.stop()))
                context = self.prompt(agent)
                self.assertIn(hooks.HEALTH_RELAY, context)
                self.assertIn("17 saved memories are ready for review", context)
                self.assertIn("three daily checks", context)
                self.assertIn("needs the user's approval", context)
                self.observe(ready=34)
                self.assertNotIn(hooks.HEALTH_RELAY, self.prompt(agent, session_id="different-chat"))
                self.observe(ready=34, blocked=True)
                blocked = self.prompt(agent)
                self.assertIn("couldn't finish a review run", blocked)
                self.assertIn("knowitall2 activity --problems", blocked)
                self.assertNotIn(hooks.HEALTH_RELAY, self.prompt(agent))
                self.now += timedelta(seconds=1)
                self.observe(ready=0, pressure=False)
                self.assertNotIn("cleared the earlier warning", self.prompt(agent, session_id="different-chat"))
                self.assertIn("cleared the earlier warning", self.prompt(agent))
                self.assertNotIn(hooks.HEALTH_RELAY, self.prompt(agent))

    def test_learning_warning_is_deduplicated_and_resuming_does_not_clear_it(self) -> None:
        old = (self.now - timedelta(hours=36)).timestamp()
        health.observe_learning(now=self.now, waiting=2, oldest=old, resumed_oldest=None,
                                budget_left=0, blocked=False)
        context = self.prompt("codex")
        self.assertIn("2 chats are waiting for final review", context)
        self.assertIn("background learning allowance was full", context)
        self.assertNotIn(hooks.HEALTH_RELAY, self.prompt("claude-code", session_id="different-chat"))
        self.now += timedelta(seconds=1)
        health.observe_learning(now=self.now, waiting=0, oldest=None, resumed_oldest=old,
                                budget_left=1, blocked=False)
        self.assertNotIn(hooks.HEALTH_RELAY, self.prompt("codex"))
        self.now += timedelta(seconds=1)
        health.observe_learning(now=self.now, waiting=0, oldest=None, resumed_oldest=None,
                                budget_left=1, blocked=False)
        self.assertNotIn(hooks.HEALTH_RELAY, self.prompt("claude-code", session_id="different-chat"))
        self.assertIn("cleared the earlier final-review warning", self.prompt("codex"))
        self.now += timedelta(seconds=1)
        health.observe_learning(now=self.now, waiting=1, oldest=old, resumed_oldest=None,
                                budget_left=0, blocked=False)
        self.assertIn("one chat is waiting", self.prompt("claude-code", session_id="different-chat"))

    def test_learning_notice_needs_a_recent_observation(self) -> None:
        from knowitall2.learning.command import _note_learning_backlog

        past = self.now - timedelta(days=2)
        health.observe_learning(now=past, waiting=1, oldest=(past - timedelta(hours=48)).timestamp(),
                                resumed_oldest=None, budget_left=0, blocked=False)
        self.assertNotIn(hooks.HEALTH_RELAY, self.prompt("claude-code"))
        state = LearnerState()
        result = {"waiting": 1, "oldest": (self.now - timedelta(hours=37)).timestamp(),
                  "held": 0, "unreadable": 0, "set_aside": 0, "engine_wait": 0,
                  "resumed_oldest": None}
        with mock.patch.object(state, "backlog", return_value=result) as backlog:
            _note_learning_backlog(state, LearnerSettings(enabled=True), blocked=True)
        self.assertTrue(backlog.call_args.kwargs["remember_waiting"])
        self.assertIn("last learning sweep reported a problem", self.prompt("claude-code"))

    def test_failed_hook_output_does_not_consume_an_alert(self) -> None:
        self.observe()

        class ClosedPipe(io.StringIO):
            def write(self, text):
                raise OSError("hook pipe is closed")

        with mock.patch("sys.stdout", ClosedPipe()):
            self.assertEqual(0, hooks.main(["codex", "prompt-submit"], stdin=self.payload()))
        self.assertIn(hooks.HEALTH_RELAY, self.prompt())

    def test_maintenance_publisher_relays_a_block_without_raw_model_output(self) -> None:
        from contextlib import closing
        from knowitall2.learning.command import _note_maintenance_pressure
        from knowitall2.learning.maintenance import Group, MaintenanceReport

        with closing(Store.open(database_path())) as store:
            row = Memory(store).remember("AsterRecorder keeps its service log in the archive.", scope="global").record
            group = Group("global", "AsterRecorder", [row], oldest_unreviewed_record=row.updated_at, review_class="first")
            report = MaintenanceReport(plan=[(group, "review")], blocked="raw failure detail remains local")
            _note_maintenance_pressure(store, report, ordinary_left=2)
        notice = self.prompt()
        self.assertIn("couldn't finish a review run", notice)
        self.assertIn("1 saved memory is ready", notice)
        self.assertNotIn(report.blocked, notice)

    def test_falling_behind_is_kept_as_a_status_and_not_written_as_a_problem(self) -> None:
        from contextlib import closing
        from knowitall2 import journal
        from knowitall2.learning import command
        from knowitall2.learning.maintenance import Group, MaintenanceReport

        self.assertIsNone(health.maintenance_status())
        with closing(Store.open(database_path())) as store:
            row = Memory(store).remember("AsterRecorder keeps its service log in the archive.", scope="global").record
            plan = [(Group("global", "AsterRecorder", [row], oldest_unreviewed_record=row.updated_at,
                           review_class="first"), "review")]
            trend = {"growing_at_cap": True, "trend_known": True}
            with mock.patch.object(command, "maintenance_pressure", return_value=trend):
                for _ in range(2):
                    command._note_maintenance_pressure(store, MaintenanceReport(plan=plan, calls=1), ordinary_left=0)
        self.assertEqual([], journal.read_problems())
        status = health.maintenance_status()
        self.assertEqual((1, 0, True, None), (status["ready"], status["calls_left"], status["growing_at_cap"],
                                              status["blocked_since"]))
        self.assertIsNotNone(status["behind_since"])
        self.assertIn("falling behind", self.prompt())   # the chat notice still tells the agent
        # Days old, it says nothing about now.
        self.assertIsNone(health.maintenance_status(datetime.now(timezone.utc) + health.STALE_MAINTENANCE))

    def test_a_run_with_no_calls_left_does_not_clear_a_blocked_warning(self) -> None:
        from contextlib import closing
        from knowitall2.learning.command import _note_maintenance_pressure
        from knowitall2.learning.maintenance import Group, MaintenanceReport

        with closing(Store.open(database_path())) as store:
            row = Memory(store).remember("AsterRecorder keeps its service log in the archive.", scope="global").record
            plan = [(Group("global", "AsterRecorder", [row], oldest_unreviewed_record=row.updated_at,
                           review_class="first"), "review")]
            _note_maintenance_pressure(store, MaintenanceReport(plan=plan, calls=2, failed=2), ordinary_left=0)
            self.assertIn("couldn't finish a review run", self.prompt())
            # No calls left, or calls whose answers settled nothing: the reviewer is not shown to work again.
            _note_maintenance_pressure(store, MaintenanceReport(plan=plan), ordinary_left=0)
            self.assertNotIn("cleared the earlier warning", self.prompt())
            _note_maintenance_pressure(store, MaintenanceReport(plan=plan, calls=1), ordinary_left=7)
            self.assertNotIn("cleared the earlier warning", self.prompt())
            settled = MaintenanceReport(plan=plan, calls=1, completed_versions={"member:k-0000000001:v"})
            _note_maintenance_pressure(store, settled, ordinary_left=6)
        self.assertIn("cleared the earlier warning", self.prompt())

    def test_pressure_follows_each_measurement_while_a_block_waits_for_work(self) -> None:
        def later(**options):
            self.now += timedelta(seconds=1)
            self.observe(ready=17, **options)

        later(pressure=True)
        self.assertIn("falling behind", self.prompt())
        later(pressure=False, worked=False)  # a fresh lease holder count with no call
        self.assertIn("cleared the earlier warning", self.prompt())
        later(pressure=True, blocked=True, worked=False)
        self.assertIn("couldn't finish a review run", self.prompt())
        saved = json.loads((moments.learner_dir() / "health" / "maintenance.json").read_text(encoding="utf-8"))
        self.assertIsNotNone(saved["blocked_since"])
        self.assertIsNotNone(saved["pressure_since"])
        later(pressure=False, worked=False)
        self.assertNotIn(hooks.HEALTH_RELAY, self.prompt())  # still blocked; pressure cleared underneath
        later(pressure=False, worked=True)
        self.assertIn("cleared the earlier warning", self.prompt())

    def test_a_gap_in_the_daily_trend_leaves_pressure_open(self) -> None:
        self.observe(ready=17, pressure=True)
        self.assertIn("falling behind", self.prompt())
        self.now += timedelta(seconds=1)
        self.observe(ready=17, pressure=None, worked=False)
        self.assertNotIn(hooks.HEALTH_RELAY, self.prompt())  # neither cleared nor repeated
        saved = json.loads((moments.learner_dir() / "health" / "maintenance.json").read_text(encoding="utf-8"))
        self.assertEqual("pressure", saved["issue"])
        self.assertTrue(saved["growing_at_cap"])

    def test_an_incident_written_by_the_earlier_format_stays_open(self) -> None:
        folder = moments.learner_dir() / "health"
        folder.mkdir(parents=True, exist_ok=True)
        started = (self.now - timedelta(hours=2)).isoformat()
        (folder / "maintenance.json").write_text(json.dumps({
            "at": started, "ready": 9, "budget_left": 0, "issue": "blocked", "started": started,
            "growing_at_cap": False}), encoding="utf-8")
        self.observe(ready=9, pressure=False, worked=False)
        saved = json.loads((folder / "maintenance.json").read_text(encoding="utf-8"))
        self.assertEqual(("blocked", started), (saved["issue"], saved["started"]))

    def test_concurrent_delivery_defers_and_does_not_consume_the_alert(self) -> None:
        self.observe()
        with health.delivery_lock():
            self.assertNotIn(hooks.HEALTH_RELAY, self.prompt())
        self.assertIn(hooks.HEALTH_RELAY, self.prompt())

    def test_session_start_delivers_or_defers_for_compaction(self) -> None:
        self.observe()
        paused = hooks.session_start(self.payload(source="compact"), agent="codex", start_learner=lambda: None)
        self.assertNotIn(hooks.HEALTH_RELAY, paused)
        normal = json.loads(hooks.session_start(self.payload(source="startup"), agent="codex",
                                                start_learner=lambda: None))
        self.assertIn(hooks.HEALTH_RELAY, normal["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn(hooks.HEALTH_RELAY, self.prompt())

    def test_old_heartbeat_requires_a_newer_completed_learner_start(self) -> None:
        self.observe(ready=0, pressure=False, at=self.now-timedelta(days=4))
        self.assertNotIn(hooks.HEALTH_RELAY, self.prompt())
        marker = moments.learner_dir() / "last-start"
        marker.write_text((self.now-timedelta(hours=1)).isoformat(), encoding="utf-8")
        with mock.patch("knowitall2.learning.state.RunLock.busy", return_value=True):
            self.assertNotIn(hooks.HEALTH_RELAY, self.prompt())
        self.assertIn("current backlog is unknown", self.prompt())

    def test_sync_notice_requires_recent_attempts_spanning_an_hour(self) -> None:
        from knowitall2 import connected

        server = connected.folder()
        server.mkdir(parents=True)
        (server / "connection.json").write_text("{}", encoding="utf-8")
        status = {"problem": "payload should not be disclosed verbatim", "problem_kind": "refused",
                  "failing_since": (self.now-timedelta(hours=2)).isoformat()}
        (server / "status.json").write_text(json.dumps({**status, "last_attempt": status["failing_since"]}),
                                            encoding="utf-8")
        self.assertNotIn(hooks.HEALTH_RELAY, self.prompt())
        (server / "status.json").write_text(json.dumps({"problem": status["problem"], "last_success": status["failing_since"],
                                                       "last_attempt": self.now.isoformat()}), encoding="utf-8")
        self.assertNotIn(hooks.HEALTH_RELAY, self.prompt())
        (server / "status.json").write_text(json.dumps({**status, "last_attempt": self.now.isoformat()}), encoding="utf-8")
        message = self.prompt("claude-code")
        self.assertIn("server refused this computer's sync requests", message)
        self.assertNotIn(status["problem"], message)
        self.assertNotIn(hooks.HEALTH_RELAY, self.prompt("codex"))
        (server / "status.json").write_text(json.dumps({"last_success": self.now.isoformat()}), encoding="utf-8")
        self.assertIn("synced successfully again", self.prompt("claude-code"))


class EncodingTests(MomentTestCase):
    """Hook output reaches the agent whatever characters memories hold (a memory with "≥" once broke briefings)."""

    TEXT = "Frames need ≥ 2 GB free → 99% ✓ before a run."

    def setUp(self) -> None:
        super().setUp()
        self.learning_on()
        self.log(commit=False).write(self.log_path, idle=False)
        moments.add_news({"reason": "commit", "status": "done", "folders": [str(self.project)],
                          "sessions": moments.session_keys(str(self.log_path), SESSION),
                          "saved": [{"id": "k-1", "text": self.TEXT}]})

    def run_hook(self, event: str) -> subprocess.CompletedProcess:
        environment = {name: value for name, value in os.environ.items() if name != "PYTHONIOENCODING"}
        environment.update({"CLAUDE_CODE_ENTRYPOINT": "claude-desktop",
                            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")})
        code = f"import sys; from knowitall2.hooks import main; raise SystemExit(main(['claude-code', '{event}']))"
        return subprocess.run([sys.executable, "-B", "-c", code], input=self.payload().encode("utf-8"),
                              capture_output=True, env=environment, timeout=60)

    def test_the_agent_gets_every_character_through_a_pipe(self) -> None:
        done = self.run_hook("prompt-submit")
        self.assertEqual(0, done.returncode, done.stderr.decode(errors="replace"))
        done.stdout.decode("ascii")  # plain ASCII, so no code page can break it
        context = json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn(self.TEXT, context)
        self.assertEqual([], moments.news_to_show(transcript=str(self.log_path), session_id=SESSION,
                                                  cwd=str(self.project)))

    def test_news_that_could_not_be_written_stays_unshown(self) -> None:
        class Broken(io.StringIO):
            def write(self, text):
                raise OSError("the pipe is closed")

        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}), \
                mock.patch("sys.stdout", Broken()):
            self.assertEqual(0, hooks.main(["claude-code", "prompt-submit"], stdin=self.payload()))
        self.assertEqual(1, len(moments.news_to_show(transcript=str(self.log_path), session_id=SESSION,
                                                     cwd=str(self.project))))

    def test_the_command_line_prints_any_memory_to_a_pipe(self) -> None:
        environment = {name: value for name, value in os.environ.items() if name != "PYTHONIOENCODING"}
        environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        source = Path(__file__).resolve().parents[1] / "src"
        saved = subprocess.run([sys.executable, "-B", "-m", "knowitall2", "remember", self.TEXT], capture_output=True,
                               env=environment, cwd=str(source), timeout=60)
        self.assertEqual(0, saved.returncode, saved.stderr.decode(errors="replace"))
        found = subprocess.run([sys.executable, "-B", "-m", "knowitall2", "recall", "frames free run"],
                               capture_output=True, env=environment, cwd=str(source), timeout=60)
        self.assertEqual(0, found.returncode, found.stderr.decode(errors="replace"))
        self.assertIn(b"Frames need", found.stdout)

    def test_detached_learning_writes_its_log_as_utf8(self) -> None:
        self.assertEqual("utf-8", hooks._learner_environment()["PYTHONIOENCODING"])


class SessionEndTests(MomentTestCase):
    def test_learns_the_rest_of_a_session_only_when_it_grew(self) -> None:
        self.learning_on()
        self.log().write(self.log_path, idle=False)
        hooks.session_end(self.payload(), start_learner=self.start_learner)
        [request] = moments.pending_requests()
        self.assertEqual("session end", request["reason"])
        moments.done_with([request])
        state = LearnerState()
        state.entry(self.log_path)["offset"] = self.log_path.stat().st_size
        state.save()
        hooks.session_end(self.payload(), start_learner=self.start_learner)
        self.assertEqual([], moments.pending_requests())


class AskedTests(MomentTestCase):
    def test_learn_finds_the_current_session_by_its_folder(self) -> None:
        self.learning_on()
        self.log(commit=False).write(self.log_path, idle=False)
        reply = hooks.request_now(cwd=self.project, agent="claude-code", reason="asked",
                                  start_learner=self.start_learner)
        self.assertIn("learning from this session now", reply)
        [request] = moments.pending_requests()
        self.assertEqual(("asked", str(self.log_path)), (request["reason"], request["transcript"]))

    def test_learn_says_when_it_cannot_find_the_session(self) -> None:
        self.learning_on()
        self.assertIn("could not find this session's log",
                      hooks.request_now(cwd=self.project, agent="claude-code", reason="asked",
                                        start_learner=self.start_learner))
        self.assertEqual([], self.started)


class StatCounter:
    """Counts file status reads, both ``os.stat`` and directory entries' ``stat()``; can make one file vanish."""

    def __init__(self, vanished: Path | None = None) -> None:
        self.calls = 0
        self.vanished = os.path.normcase(str(vanished)) if vanished else None
        self.real_stat, self.real_scandir = os.stat, os.scandir
        self.seen: dict[str, int] = {}

    def stat(self, path, *arguments, **options):
        self.calls += 1
        name = os.path.normcase(os.fsdecode(path))
        self.seen[name] = self.seen.get(name, 0) + 1
        if name == self.vanished and self.seen[name] > 1:
            raise FileNotFoundError(2, "deleted since it was listed", name)  # listed, then deleted
        return self.real_stat(path, *arguments, **options)

    def scandir(self, path="."):
        counter = self

        class Entry:
            def __init__(self, entry) -> None:
                self._entry = entry

            def __getattr__(self, name):
                return getattr(self._entry, name)

            def __fspath__(self) -> str:
                return self._entry.path

            def stat(self, **options):
                counter.calls += 1
                if os.path.normcase(self._entry.path) == counter.vanished:
                    raise FileNotFoundError(2, "deleted since it was listed", self._entry.path)
                return self._entry.stat(**options)

        class Listing:
            def __init__(self) -> None:
                self._listing = counter.real_scandir(path)

            def __enter__(self):
                return self

            def __exit__(self, *details) -> None:
                self._listing.close()

            def __iter__(self):
                return (Entry(entry) for entry in self._listing)

            def close(self) -> None:
                self._listing.close()

        return Listing()

    def __enter__(self) -> "StatCounter":
        self._patches = [mock.patch("os.stat", self.stat), mock.patch("os.scandir", self.scandir)]
        for patch in self._patches:
            patch.start()
        return self

    def __exit__(self, *details) -> None:
        for patch in reversed(self._patches):
            patch.stop()


class SessionLogLookupTests(MomentTestCase):
    def codex_log(self, day: datetime, name: str, cwd: Path, *, age_days: float = 0) -> Path:
        log = self.root / "codex" / "sessions" / day.strftime("%Y") / day.strftime("%m") / day.strftime("%d") / name
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(json.dumps({"type": "session_meta", "payload": {"id": name, "cwd": str(cwd)}}) + "\n",
                       encoding="utf-8")
        if age_days:
            moment = datetime.now().timestamp() - age_days * 86400
            os.utime(log, (moment, moment))
        return log

    def test_finds_the_current_codex_session_among_thousands_without_reading_them_all(self) -> None:
        elsewhere = self.root / "elsewhere"
        for number in range(2000):
            self.codex_log(datetime(2025, 1, 1 + number % 28), f"rollout-{number:05d}.jsonl", elsewhere,
                           age_days=30 + number / 1000)
        current = self.codex_log(datetime.now(), "rollout-current.jsonl", self.project)
        with StatCounter() as counter:
            self.assertEqual(current, moments.newest_session_log(self.project, "codex", within_minutes=10))
        self.assertLess(counter.calls, 50)

    def test_finds_a_codex_session_that_began_days_ago_and_remembers_it(self) -> None:
        for number in range(50):
            self.codex_log(datetime(2025, 1, 1 + number % 28), f"rollout-{number:05d}.jsonl", self.root / "elsewhere",
                           age_days=30)
        started = self.codex_log(datetime.now() - timedelta(days=4), "rollout-long.jsonl", self.project)
        self.assertEqual(started, moments.newest_session_log(self.project, "codex", within_minutes=10))
        with StatCounter() as counter:  # the server's next tool call
            self.assertEqual(started, moments.newest_session_log(self.project, "codex", within_minutes=10))
        self.assertLess(counter.calls, 10)
        # A new session in the same folder takes over.
        newer = self.codex_log(datetime.now(), "rollout-new.jsonl", self.project)
        os.utime(started, (datetime.now().timestamp() - 60,) * 2)
        self.assertEqual(newer, moments.newest_session_log(self.project, "codex", within_minutes=10))

    def test_a_log_deleted_while_looking_is_skipped(self) -> None:
        self.log(commit=False).write(self.log_path, idle=False)
        gone = self.root / "claude" / "projects" / "C--work-other" / "gone.jsonl"
        LogBuilder(self.project).user("Earlier work.").write(gone, idle=False)
        with StatCounter(vanished=gone):
            self.assertEqual(self.log_path, moments.newest_session_log(self.project, "claude-code"))
        codex_gone = self.codex_log(datetime.now(), "rollout-gone.jsonl", self.project)
        with StatCounter(vanished=codex_gone):
            self.assertIsNone(moments.newest_session_log(self.project, "codex"))


class RequestLearningTests(MomentTestCase):
    def run_requests(self, extractor) -> str:
        output = io.StringIO()
        with redirect_stdout(output), \
                mock.patch("knowitall2.learning.command.build_engine", return_value=extractor), \
                mock.patch("knowitall2.learning.command.run_catalog", return_value=CatalogReport()):
            self.assertEqual(0, main(["learn", "--requests"]))
        return output.getvalue()

    def test_a_requested_session_is_learned_while_active_and_the_news_is_shown(self) -> None:
        self.learning_on()
        self.log().write(self.log_path, idle=False)  # still active: the regular pass would wait
        self.stop()
        extractor = FakeExtractor([[
            {"text": "The homelab router runs OpenWrt 23.05.3.", "kind": "fact", "subjects": ["router"],
             "scope": "global", "evidence": "DISTRIB_RELEASE='23.05.3'"},
            {"text": "The router's admin page is at 10.20.30.1 and nowhere else.", "kind": "fact", "subjects": [],
             "scope": "global", "evidence": "a quote that is nowhere in the session"},
        ]])
        self.run_requests(extractor)
        self.assertEqual(1, len(extractor.dossiers))
        self.assertEqual([], moments.pending_requests())
        [entry] = moments.news()
        self.assertEqual(("commit", "done", 1), (entry["reason"], entry["status"], len(entry["saved"])))
        self.assertEqual("evidence not in the session", entry["turned_down"][0]["reason"])
        message = self.stop()["systemMessage"]
        self.assertIn("KnowItAll2 learned 1 thing from this session (after your commit 1a2b3c4):", message)
        self.assertIn("The homelab router runs OpenWrt 23.05.3.", message)
        self.assertNotIn("turned down", message)
        self.assertIsNone(moments.read_now())

    def test_work_is_learned_whatever_the_daily_limit_and_still_counts_toward_it(self) -> None:
        # The daily limit holds back only background learning; the user's work never waits for it.
        save_settings(LearnerSettings(enabled=True, max_calls_per_day=1))
        state = LearnerState()
        state.record_call(at=datetime.now(timezone.utc), session="x", outcome="ok")
        state.save()
        self.log().write(self.log_path, idle=False)
        self.stop()
        extractor = FakeExtractor([[]])
        self.run_requests(extractor)
        self.assertEqual(1, len(extractor.dossiers))
        [entry] = moments.news()
        self.assertEqual("done", entry["status"])
        self.assertEqual(2, LearnerState().calls_since(datetime.now(timezone.utc) - timedelta(days=1)))

    def test_work_and_the_filing_after_it_count_as_work_not_against_upkeeps_allowance(self) -> None:
        self.learning_on()
        self.log().write(self.log_path, idle=False)
        self.stop()
        extractor = FakeExtractor([[
            {"text": "The homelab router runs OpenWrt 23.05.3.", "kind": "fact", "subjects": ["router"],
             "scope": "global", "evidence": "DISTRIB_RELEASE='23.05.3'"},
        ]])
        with redirect_stdout(io.StringIO()), \
                mock.patch("knowitall2.learning.command.build_engine", return_value=extractor), \
                mock.patch("knowitall2.learning.command.run_catalog", return_value=CatalogReport()) as filing:
            self.assertEqual(0, main(["learn", "--requests"]))
        self.assertEqual("work", filing.call_args.kwargs.get("origin"))
        self.assertTrue(filing.call_args.kwargs["coalesce_filing"])
        self.assertEqual(["work"], [call.get("origin") for call in LearnerState().calls])

    def test_what_is_learned_is_filed_under_the_project_the_work_was_in(self) -> None:
        self.learning_on()
        other = make_repository(self.root / "work" / "beta", "https://gitlab.example.com/me/beta.git")
        store = Store.open(database_path())
        try:
            Memory(store, agent="cli").project_for(other)  # KnowItAll2 has seen project beta
        finally:
            store.close()
        builder = LogBuilder(self.project).user("Let's fix the release in beta.")
        for number in range(3):
            builder.tool(f"b{number}", "Bash", {"command": f'cat "{other / f"release{number}.md"}"'},
                         "Beta ships with make release from the main branch.")
        builder.tool("c1", "Bash", {"command": f'git -C "{other}" commit -m "Fix release"'}, COMMIT_OUTPUT)
        builder.assistant(text("Fixed and committed.")).write(self.log_path, idle=False)
        self.stop()
        extractor = FakeExtractor([[
            {"text": "Beta ships with make release from the main branch.", "kind": "procedure", "subjects": ["beta"],
             "scope": "project", "evidence": "Beta ships with make release from the main branch."},
        ]])
        self.run_requests(extractor)
        self.assertIn("worked in project beta", extractor.dossiers[0].text)
        store = Store.open(database_path())
        try:
            [row] = store.list_active(project_id=None, scope="everywhere", limit=5)
            self.assertEqual("beta", row.project_name)
        finally:
            store.close()

    def test_an_unusable_engine_is_news_too(self) -> None:
        self.learning_on()
        self.log().write(self.log_path, idle=False)
        self.stop()
        output = io.StringIO()
        with redirect_stdout(output), mock.patch("knowitall2.learning.command.build_engine", return_value=None), \
                redirect_stdout(io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(1, main(["learn", "--requests"]))
        [entry] = moments.news()
        self.assertEqual("stopped", entry["status"])
        self.assertIn("could not learn from this session: neither Claude Code nor Codex was found", self.stop()["systemMessage"])


class NewsEntryTests(unittest.TestCase):
    def test_counts_each_outcome(self) -> None:
        from knowitall2.learning.command import news_entry

        report = LearnReport(results=[
            {"outcome": "saved", "ids": ["k-1"], "text": "one"},
            {"outcome": "saved with a question", "ids": ["k-2", "k-0"], "text": "two"},
            {"outcome": "updated", "ids": ["k-3", "k-9"], "text": "three"},
            {"outcome": "already known", "ids": ["k-4"], "text": "four"},
            {"outcome": "rejected (secret)", "ids": [], "text": None},
        ])
        entry = news_entry(report, LearnerSettings(), reason="asked", run="r-1", requests=[])
        self.assertEqual((2, 1, 1, 1, 1), (len(entry["saved"]), entry["questions"], len(entry["updated"]),
                                           entry["already_known"], len(entry["turned_down"])))
        self.assertEqual({"text": "", "reason": "secret"}, entry["turned_down"][0])


class HookSpeedTests(unittest.TestCase):
    def test_the_end_of_turn_hook_stays_light(self) -> None:
        # The hook runs after every turn: it must not load the memory store or the learner.
        import subprocess
        import sys

        code = ("import sys, knowitall2.hooks; "
                "print(any(name in sys.modules for name in "
                "('knowitall2.store', 'knowitall2.memory', 'knowitall2.learning.learner', 'sqlite3')))")
        source = Path(__file__).resolve().parents[1] / "src"
        done = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PYTHONPATH": str(source)})
        self.assertEqual("False", done.stdout.strip(), done.stderr)

    def test_the_hook_after_every_shell_command_loads_only_the_light_module(self) -> None:
        # It runs after every Bash and PowerShell command (0.11.1): the user accepted about 0.16 s a command
        # (2026-10-13), so it reads one precompiled index and never the store, the memory, or the other hooks.
        heavy = ("sqlite3", "knowitall2.store", "knowitall2.memory", "knowitall2.hooks", "knowitall2.secrets",
                 "knowitall2.known", "knowitall2.chats", "knowitall2.learning", "knowitall2.connected",
                 "urllib.request", "subprocess", "pathlib")
        source = Path(__file__).resolve().parents[1] / "src"
        with tempfile.TemporaryDirectory() as folder:
            rule = {"id": "k-0000000001", "text": "Write the script with the Write tool.", "verification": "observed",
                    "shell": "bash", "programs": [], "pattern": "heredoc-escapes", "chats": 3}
            index = {"version": 2, "rules": [rule], "errors": [
                {"id": "k-0000000002", "text": "Use rg -g.", "verification": "observed", "phrase": "os error 123",
                 "rule": False}]}
            (Path(folder) / "commands.json").write_text(json.dumps(index), encoding="utf-8")
            payload = json.dumps({"hook_event_name": "PostToolUse", "session_id": SESSION, "cwd": folder,
                                  "tool_name": "Bash", "tool_input": {"command": "python - <<'EOF'\nprint('a')\nEOF"},
                                  "tool_response": {"stdout": "rg: x (os error 123)", "stderr": ""}})
            code = ("import json, sys; from knowitall2.commands import main; "
                    f"out = main('claude-code', {folder!r}, sys.stdin.buffer.read()); "
                    "loaded = [name for name in " + repr(heavy) + " if name in sys.modules or any("
                    "module.startswith(name + '.') for module in sys.modules)]; "
                    "print(json.dumps([json.loads(out)['hookSpecificOutput']['additionalContext'], loaded]))")
            done = subprocess.run([sys.executable, "-B", "-c", code], input=payload.encode("utf-8"),
                                  capture_output=True, timeout=60, env={**os.environ, "PYTHONPATH": str(source)})
            context, loaded = json.loads(done.stdout)
            self.assertEqual([], loaded, done.stderr)
            self.assertIn("k-0000000001", context)
            self.assertIn("k-0000000002", context)

    def test_the_registered_hook_route_after_a_command_imports_nothing_it_can_do_without(self) -> None:
        # Review 2026-10-14, E-L1: the route as Claude Code runs it (hook_entry, the launcher, run_hook) loaded
        # runpy, pkgutil, typing, pathlib, and hashlib: about 50 ms of each command's budget.
        from knowitall2.agents import claude_code
        from knowitall2.agents.base import ServerLaunch

        heavy = ("typing", "pathlib", "runpy", "pkgutil", "hashlib", "_hashlib", "sqlite3", "urllib.parse",
                 "knowitall2.paths", "knowitall2.store", "knowitall2.memory", "knowitall2.hooks")
        source = Path(__file__).resolve().parents[1] / "src"
        with tempfile.TemporaryDirectory() as folder:
            launch = ServerLaunch(sys.executable, (), {"PYTHONPATH": str(source), "KNOWITALL2_HOME": folder})
            with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": folder}):
                entry = claude_code.hook_entry(launch, "PostToolUse")
                launcher = claude_code.hook_launcher_path()
            launcher.parent.mkdir(parents=True)
            launcher.write_text(claude_code.render_launcher(launch), encoding="utf-8")
            rule = {"id": "k-0000000001", "text": "Write the script with the Write tool.", "verification": "observed",
                    "shell": "bash", "programs": [], "pattern": "heredoc-escapes", "chats": 3}
            (Path(folder) / "commands.json").write_text(json.dumps({"version": 2, "rules": [rule], "errors": []}),
                                                        encoding="utf-8")
            payload = json.dumps({"hook_event_name": "PostToolUse", "session_id": SESSION, "cwd": folder,
                                  "tool_name": "Bash", "tool_input": {"command": "python - <<'EOF'\nprint('a')\nEOF"},
                                  "tool_response": {"stdout": "a", "stderr": ""}})
            done = subprocess.run([entry["command"], "-X", "importtime", *entry["args"]], input=payload.encode(),
                                  capture_output=True, timeout=60, env={**os.environ, "KNOWITALL2_HOME": folder})
        loaded = {line.rsplit("|", 1)[-1].strip() for line in done.stderr.decode("utf-8", "replace").splitlines()
                  if line.startswith("import time:")}
        self.assertIn("k-0000000001", json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertIn("knowitall2.commands", loaded)
        self.assertEqual([], [name for name in heavy if name in loaded])

    def test_codexs_registered_after_command_hook_imports_nothing_it_can_do_without(self) -> None:
        # 0.11.2: the command as registered in hooks.json, run by Codex after every shell command.
        import shlex

        from knowitall2.agents import codex
        from knowitall2.agents.base import ServerLaunch, render_hook_launcher

        heavy = ("typing", "pathlib", "runpy", "pkgutil", "hashlib", "_hashlib", "sqlite3", "urllib.parse",
                 "knowitall2.paths", "knowitall2.store", "knowitall2.memory", "knowitall2.hooks")
        source = Path(__file__).resolve().parents[1] / "src"
        with tempfile.TemporaryDirectory() as folder:
            launch = ServerLaunch(sys.executable, (), {"PYTHONPATH": str(source), "KNOWITALL2_HOME": folder})
            with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": folder}):
                entry = codex.hook_entry(launch, "PostToolUse")
                launcher = codex.hook_launcher_path()
            launcher.parent.mkdir(parents=True)
            launcher.write_text(render_hook_launcher(launch, "codex"), encoding="utf-8")
            rule = {"id": "k-0000000001", "text": "Assign the foreach output first.", "verification": "observed",
                    "shell": "powershell", "programs": [], "pattern": "foreach-pipe", "chats": 3}
            (Path(folder) / "commands.json").write_text(json.dumps({"version": 2, "rules": [rule], "errors": []}),
                                                        encoding="utf-8")
            payload = json.dumps({"hook_event_name": "PostToolUse", "session_id": SESSION, "cwd": folder,
                                  "tool_name": "Bash", "tool_input": {
                                      "command": "\"C:\\pwsh.exe\" -Command 'foreach ($x in 1..3) { $x } | Out-String'"},
                                  "tool_response": "1\r\n"})
            words = shlex.split(entry["command"])
            done = subprocess.run([words[0], "-X", "importtime", *words[1:]], input=payload.encode(),
                                  capture_output=True, timeout=60, env={**os.environ, "KNOWITALL2_HOME": folder})
        loaded = {line.rsplit("|", 1)[-1].strip() for line in done.stderr.decode("utf-8", "replace").splitlines()
                  if line.startswith("import time:")}
        self.assertIn("k-0000000001", json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual([], [name for name in heavy if name in loaded])

    def test_with_learning_off_and_no_server_the_turn_and_session_end_hooks_load_no_network_code(self) -> None:
        heavy = ("urllib.request", "http.client", "knowitall2.connected", "knowitall2.secrets", "sqlite3")
        source = Path(__file__).resolve().parents[1] / "src"
        with tempfile.TemporaryDirectory() as folder:
            environment = {**os.environ, "PYTHONPATH": str(source), "KNOWITALL2_HOME": str(Path(folder) / "data"),
                           "CLAUDE_CONFIG_DIR": str(Path(folder) / "claude"), "CODEX_HOME": str(Path(folder) / "codex")}
            payload = json.dumps({"session_id": SESSION, "cwd": folder,
                                  "transcript_path": str(Path(folder) / "session.jsonl")})
            for event in ("stop", "session-end"):
                code = ("import json, sys; from knowitall2.hooks import main; "
                        f"code = main(['claude-code', '{event}']); "
                        f"print(json.dumps([code, [name for name in {heavy!r} if name in sys.modules]]))")
                done = subprocess.run([sys.executable, "-B", "-c", code], input=payload, capture_output=True,
                                      text=True, timeout=60, env=environment)
                self.assertEqual([0, []], json.loads(done.stdout), (event, done.stderr))


if __name__ == "__main__":
    unittest.main()
