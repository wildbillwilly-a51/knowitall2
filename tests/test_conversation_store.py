"""What conversation history keeps, and what it must never keep: synthetic chats and temporary folders only."""

import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

import _support  # noqa: F401
from _chats import NOW, ClaudeChat, CodexChat, at, touched

from knowitall2 import conversation_delete, conversation_log, conversation_settings, conversation_store, conversation_work
from knowitall2.conversation_log import LIVE, NOT_TYPED, asks_not_to_record
from knowitall2.conversation_store import Archive, archive_path
from knowitall2.conversations import Source, order, point_at
from knowitall2.learning import codex_store, transcripts
from knowitall2.store import Store

SECRET = "ghp_" + "x" * 36


class HistoryCase(unittest.TestCase):
    """A data home, both agents' log folders, a memory database and the history, all temporary."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = mock.patch.dict(os.environ, {
            "KNOWITALL2_HOME": str(self.root / "home"), "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
            "CODEX_HOME": str(self.root / "codex")})
        environment.start()
        self.addCleanup(environment.stop)
        (self.root / "home").mkdir()
        self.store = Store.open(self.root / "home" / "knowitall2.db")
        self.addCleanup(self.store.close)
        self._archive = None

    @property
    def archive(self) -> Archive:
        if self._archive is None:
            self._archive = Archive()
            self.addCleanup(self._archive.close)
        return self._archive

    def turn_on(self, *, minutes: float = -60, old: bool = False, **limits) -> None:
        settings = conversation_settings.turned_on(conversation_settings.load(), now=NOW + timedelta(minutes=minutes))
        settings = conversation_settings.limited(settings, **limits)
        conversation_settings.save(conversation_settings.replace(settings, old_chats=old or settings.old_chats))

    def work(self, *, now=NOW, seconds: float = 60) -> conversation_work.PassReport:
        report = conversation_work._pass(self.archive, self.store, seconds=seconds, now=now)
        return report

    def words(self, archive: Archive | None = None) -> list[str]:
        return [row[0] for row in (archive or self.archive).db.execute("SELECT body FROM entries ORDER BY chat, position")]

    def assert_nowhere_on_disk(self, text: str) -> None:
        for path in archive_path().parent.iterdir():
            self.assertNotIn(text.encode(), path.read_bytes(), path.name)


class ConsentTests(HistoryCase):
    def test_nothing_is_kept_or_created_until_history_is_turned_on(self) -> None:
        ClaudeChat(self.root).user("Keep the build status")
        self.assertFalse(conversation_settings.load().on)
        self.assertIsNone(conversation_work.run(now=NOW))
        self.assertFalse(archive_path().parent.exists())

    def test_learning_being_on_does_not_turn_history_on(self) -> None:
        (self.root / "home" / "config.json").write_text(json.dumps({"learning": {"enabled": True}}))
        ClaudeChat(self.root).user("Keep the build status")
        self.assertIsNone(conversation_work.run(now=NOW))
        self.assertFalse(archive_path().exists())

    def test_only_what_is_said_while_on_is_kept(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("before it was on")            # minute 1
        chat.minute = 10
        self.turn_on(minutes=10)
        chat.user("while it was on")             # minute 11
        settings = conversation_settings.turned_off(conversation_settings.load(), now=NOW + timedelta(minutes=20))
        conversation_settings.save(settings)
        self.assertEqual(0, self.work().read)    # off: nothing is read
        chat.minute = 25
        chat.user("while it was off again")
        self.turn_on(minutes=30)
        chat.minute = 35
        chat.user("on once more")
        self.work()
        self.assertEqual(["while it was on", "on once more"], self.words())
        self.assertTrue(self.archive.conversations()[0]["partial"])

    def test_old_chats_are_a_separate_choice_and_never_add_what_was_said_while_off(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("an old question")
        self.turn_on(minutes=5)
        chat.minute = 6
        chat.user("a new question")
        self.work()
        self.assertEqual(["a new question"], self.words())
        self.turn_on(old=True)
        self.work()   # the log did not change; the permission did
        self.assertEqual(["an old question", "a new question"], self.words())

    def test_a_damaged_setting_never_turns_it_on(self) -> None:
        for section in ({"on": "true", "periods": [[at(0), None]]}, {"on": True}, {"on": True, "periods": "x"},
                        {"on": True, "periods": [["nonsense", None]]}, {"on": 1, "periods": [[at(0), None]]}, []):
            with self.subTest(section=section):
                (self.root / "home" / "config.json").write_text(json.dumps({"conversations": section}))
                self.assertFalse(conversation_settings.load().on)

    def test_settings_keep_the_rest_of_the_file(self) -> None:
        path = self.root / "home" / "config.json"
        path.write_text(json.dumps({"learning": {"enabled": True}, "other": 1}))
        self.turn_on()
        self.assertEqual({"enabled": True}, json.loads(path.read_text())["learning"])
        path.write_text("{ not json")
        with self.assertRaises(ValueError):
            self.turn_on()
        self.assertEqual("{ not json", path.read_text())


class NoRecordTests(HistoryCase):
    ASKS = ("Don't record this chat.", "THis chat does not get recorded int he project", "Please do not save this conversation",
            "never learn from this session", "Off the record: which vendor is worse?", "Keep this chat off the record please",
            "This conversation should stay off the record.", "don’t keep any record of our conversation")
    DOES_NOT = ('The rule fires on "don\'t record this chat" in a message', "Why was this chat not recorded?",
                "If the user says don't record this chat, skip it", "Never store the session token in the log",
                "Don't save this session's cookie", "When I say do not record this conversation, what happens?",
                "Record this chat", "> Don't record this chat\nwhat does this line do?",
                "Do not save the conversation table until the user clicks", "don't record the session id")
    # From the review of 24 December 2026: what people write, and what is about a program or an earlier chat instead.
    ALSO_ASKS = (
        "Hi Claude, please don't record this chat, it has client data",
        "Don't record this chat with your memory tool",
        'Do not save this chat to KnowItAll2',
        'I do not want this conversation saved anywhere',
        "Please don't record this chat in your notes",
        "Before we start, don't record this chat.",
        "One more thing: don't record this chat",
        "From now on don't record this chat",
        "Don't record this chat for me",
        'I need you to not record this chat',
        "Actually don't record this chat",
        'Also, never record this chat',
        "Don't record this chat until I say so",
        "Don't record this chat, whether or not it seems useful",
        "Sorry, please don't record this chat",
        "FYI don't record this chat",
        'Can we not record this chat?',
        'Could you please not save this conversation?',
        "Don't record this chat session",
        "Let's not record this chat",
        "Important: don't record this chat",
        "1. Don't record this chat",
        "Please don't record this chat.",
        "I don't want this chat recorded.",
        "I don't want you to record this chat.",
        "Don't save or record this chat.",
        "don't record or learn from this chat",
        'Do not store or log this conversation.',
        "If possible, don't record this chat.",
        "I'd like you not to record this chat.",
        'I would like this conversation not to be recorded.',
        "As I said, don't record this chat.",
        "I said don't record this chat!",
        "For this test, don't record this chat.",
        'Could you not record this chat?',
        'Please leave this chat out of the history.',
        'Keep this chat out of the history.',
        "Don't record this conversation's contents",
        "this chat is private, don't save it",
        "Don't add this chat to the conversation history.",
        "Don't record this Claude session.",
        "don't record this coding session",
        "Please don't save anything from this chat",
        'No recording of this chat please',
        'Don’t record this chat',
        "don't record *this* chat",
        "**Don't record this chat**",
        "Don't record this chat (it has client data)",
        "Don't record what we say in this chat",
        "Make sure this chat isn't recorded",
    )
    ALSO_DOES_NOT = (
        "Forget this discussion, let's go with option B.",
        'Forget this thread, use asyncio instead',
        'forget this session and open a new one',
        "# Don't store this session\nsession.close()",
        'Do not archive this thread, it is still open',
        "Don't log this session, only the count",
        "Review this diff:\n+    # don't log this session\n+    log = None",
        "Todo:\n- don't save this session\n- add a retry",
        "I don't want this session saved, it should only live in memory",
        'This session should not be saved: SaveChanges() must not run on it',
        'Never store this session, it holds the auth token',
        "The unit test says so and don't save this conversation, but the app does",
        'Keep this discussion out of the records',
        "I don't remember this conversation",
        "Don't remember this session as trusted",
        'Forget this conversation, start fresh',
        'never log this thread, it floods the console',
        "don't save this session to history",
        'This thread must not be logged',
        'def f():\n    """x"""\n    # Do not save this session, the caller commits\n    s.flush()',
        'Forget our discussion, what is the weather',
        "Forget this chat.", "Don't record this session until the user hangs up",
        "I don't remember our conversation about the backup job, can you remind me?",
        "I don't remember this conversation at all, what were we doing?",
        "Sorry, I don't remember our discussion of the ports.",
        'The app must not lose data: never store the conversation in localStorage.',
        "Don't save the conversation until the user clicks Send.",
        'Do not log the conversation to the server, only the message count.',
        "Fix this bug: the conversation can't be saved after a reload.",
        'When I click export I get an error that the chat can not be saved.',
        "The chat won't be saved, please fix the bug",
        'The conversation should not be stored in Redis, use Postgres',
        "Please don't keep this session open, close the SSH connection.",
        "Don't keep this thread alive after the socket closes.",
        "don't keep this conversation going in circles, just fix it",
        'Stop recording the conversation when the user hangs up the call.',
        "We don't log the chat today. Add logging for it.",
        'Never save the chat before validating it.',
        'Do not archive this thread in Slack yet',
        'The chat is not to be deleted',
        "don't save this session to disk, use an in-memory store",
        "You don't remember our conversation from yesterday, so here is the context.",
        "I never saved the chat, so it's gone",
        # Of something not named: the agent, who knows what is meant, leaves the chat out with its own tool.
        "Don't record this.", "Please do not record any of this.",
    )

    def test_the_request_is_recognised_and_a_quoted_or_supposed_one_is_not(self) -> None:
        for text in (*self.ASKS, *self.ALSO_ASKS):
            with self.subTest(asks=text):
                self.assertTrue(asks_not_to_record(text))
        for text in (*self.DOES_NOT, *self.ALSO_DOES_NOT):
            with self.subTest(does_not=text):
                self.assertFalse(asks_not_to_record(text))

    def test_what_stands_around_a_request_does_not_hide_it(self) -> None:
        ask = "Don't record this chat."
        for text in (f"# Plan\n\nFix the pump.\n\n{ask}", f"// a comment\nx = 1\n{ask}", f"> earlier words\n{ask}",
                     f"```\ncode\n```\n{ask}", f"one ``` unclosed\n{ask}", f"a stray ```\n{ask}\n```\ncode\n```",
                     f'The 19" rack is here. {ask} Use the 24" one.', "pasted line\n" * 2000 + ask + "\npasted" * 2000,
                     "it's " * 3000 + "done. " + ask):
            with self.subTest(text=text[:20]):
                self.assertTrue(asks_not_to_record(text))
        self.assertFalse(asks_not_to_record(f"```\n{ask}\n```\nwhat does this print?"))
        self.assertFalse(asks_not_to_record(f'It printed "{ask}" and stopped'))

    def test_long_and_odd_text_is_read_quickly(self) -> None:
        for text in ("\n" * 50_000 + "save", "save\n" * 20_000, "don't record " * 5_000, "it's saved " * 20_000,
                     "`save " * 20_000, "```save " * 5_000, '"save ' * 20_000, "save. " + " " * 50_000 + "y",
                     "save x" + "_" * 20_000 + "b", "save " + "“a " * 20_000, "save " + "- " * 900):
            with self.subTest(text=text[:10]):
                started = time.perf_counter()
                self.assertFalse(asks_not_to_record(text))
                self.assertLess(time.perf_counter() - started, 2)

    def test_a_branch_made_before_the_request_loses_the_words_it_copied_too(self) -> None:
        self.turn_on()
        for stored_first in (True, False):
            with self.subTest(stored_first=stored_first):
                chat = ClaudeChat(self.root)
                chat.user(f"The marmalade plan {stored_first}")
                fork = chat.branch(self.root, upto=1)
                fork.user(f"The branch goes on {stored_first}")
                if stored_first:
                    self.work()
                chat.user("Don't record this chat.")
                self.work()
                self.assertNotIn(f"The marmalade plan {stored_first}", self.words())
                self.assertIn(f"The branch goes on {stored_first}", self.words())

    def test_a_request_read_wrongly_can_be_undone_but_not_a_deletion(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root)
        chat.user("The marmalade plan")
        fork = chat.branch(self.root, upto=1)
        fork.user("The branch goes on")
        chat.user("Don't record this chat.")
        self.work()
        self.assertEqual(["The branch goes on"], self.words())
        conversation_delete.include(self.store, chat.session, now=at(chat.minute))
        self.work()
        self.assertIn("The marmalade plan", self.words())
        self.assertIn("Don't record this chat.", self.words())
        family = Source(fork.agent, fork.session, fork.path.name).family
        conversation_delete.delete(self.archive, self.store, family, fork.agent, fork.session, with_knowledge=False)
        conversation_delete.include(self.store, fork.session)
        chat.user("and on")
        self.work()
        # What the user deleted stays deleted, also in the chat that was let in again.
        self.assertEqual({"Don't record this chat.", "and on"}, set(self.words()))

    def test_a_request_made_after_an_undone_one_counts(self) -> None:
        self.turn_on()
        for ask in (lambda chat: chat.user("Don't save this conversation, said the walrus"),
                    lambda chat: chat.queues("Please don't record this chat."),
                    lambda chat: chat.tool("mcp__knowitall2__conversations", {"action": "exclude"}, "left out")):
            chat = ClaudeChat(self.root)
            chat.user("Don't save this conversation, said the walrus")
            self.work()
            conversation_delete.include(self.store, chat.session, now=at(chat.minute))
            self.work()
            self.assertEqual(1, len(self.words()))
            ask(chat)
            self.work()
            self.assertEqual([], self.words())

    def test_undoing_a_request_does_not_bring_back_a_deleted_chat_from_a_second_folder(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root)
        chat.user("The marmalade plan")
        self.work()
        family = Source(chat.agent, chat.session, chat.path.name).family
        conversation_delete.delete(self.archive, self.store, family, chat.agent, chat.session, with_knowledge=False)
        chat.user("Don't record this chat.")
        chat.user("more marmalade")
        other = chat.path.parent.parent / "C--other" / chat.path.name
        other.parent.mkdir()
        shutil.copy2(chat.path, other)
        self.work()
        conversation_delete.include(self.store, chat.session, now=at(chat.minute))
        self.work()
        self.assertEqual([], self.words())
        self.assertTrue(self.archive.is_deleted(chat.session))

    def test_a_later_request_removes_what_was_kept_for_good(self) -> None:
        self.turn_on()
        for make in (ClaudeChat, CodexChat):
            with self.subTest(agent=make.agent):
                chat = make(self.root)
                chat.user("The marmalade plan")
                chat.says("Noted: marmalade")
                self.work()
                self.assertTrue(self.archive.find("marmalade"))
                chat.user("Don't record this conversation.")
                self.work()
                self.assertEqual([], self.archive.find("marmalade"))
                chat.user("More marmalade")   # resumed later
                self.work()
                self.assertEqual([], self.archive.find("marmalade"))
                self.assertTrue(self.archive.is_blocked(Source(chat.agent, chat.session, "x").family))
        self._archive.close()
        self.assert_nowhere_on_disk("marmalade")

    def test_a_branch_of_a_chat_that_asked_is_left_out_too(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root)
        chat.user("The marmalade plan")
        chat.user("Do not record this chat")
        chat.branch(self.root, upto=2).user("and on with marmalade")
        self.work()
        self.assertEqual([], self.words())


class ScreeningTests(HistoryCase):
    def test_secrets_pasted_text_reasoning_and_helpers_are_never_written(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root)
        chat.user(f"the token is {SECRET} ok")
        chat.user("look at this <pasted_content id=1>zebra stripes</pasted_content> please")
        chat.record("assistant", [{"type": "thinking", "thinking": "zebra reasoning"}])
        chat.record("assistant", [{"type": "text", "text": "zebra helper"}], isSidechain=True)
        chat.record("user", "zebra meta", isMeta=True)
        chat.user("<system-reminder>zebra reminder</system-reminder>go on")
        chat.runs("cat notes", "zebra output")
        self.work()
        kept = "\n".join(self.words())
        self.assertIn("look at this", kept)
        self.assertIn("go on", kept)
        self.assertNotIn("zebra", kept)
        self._archive.close()
        self.assert_nowhere_on_disk(SECRET)

    def test_other_programs_runs_and_helper_sessions_are_not_the_users_chats(self) -> None:
        self.turn_on()
        ClaudeChat(self.root).user("brief from a script", entrypoint="sdk-cli")
        CodexChat(self.root, source="exec").user("brief from a script")
        CodexChat(self.root, source={"subagent": "x"}).user("brief for a helper")
        self.work()
        self.assertEqual([], self.words())

    def test_a_failed_command_leaves_a_short_screened_excerpt(self) -> None:
        self.turn_on()
        chat, codex = ClaudeChat(self.root), CodexChat(self.root)
        for one in (chat, codex):
            one.user("run the tests")
            one.runs("deploy --token " + SECRET, "x" * 900 + "\nboom: disk full", code=3)
            one.runs("ls", "fine")
        self.work()
        failures = [row[0] for row in self.archive.db.execute("SELECT body FROM entries WHERE role='failure'")]
        self.assertEqual(2, len(failures))
        for text in failures:
            self.assertIn("boom: disk full", text)
            self.assertNotIn(SECRET, text)
            self.assertLess(len(text), 700)

    def test_a_secret_is_screened_before_an_excerpt_is_cut(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root)
        chat.user("go")
        chat.runs("x" * (conversation_log.FAILURE_CHARACTERS - 20) + " " + SECRET, "no", code=1)
        self.work()
        self.assertNotIn("ghp_", "\n".join(self.words()))


class LiveReadTests(HistoryCase):
    def test_what_a_live_read_showed_is_withheld_with_its_repeats_and_the_rest_is_kept(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root)
        chat.user("What is the plan for the switches?")
        chat.says("We replace them in May.")
        chat.user("How many are down now?")
        chat.runs("knowitall2 source read librenms devices",
                  "[knowitall2 live read: not kept]\nswitch core-sw01 at 10.20.30.40 is down since 04:12")
        chat.says("Only one of them is down.")
        chat.user("Thanks. So core-sw01 at 10.20.30.40 is down; order a spare.")
        chat.says("I will draft the order.")
        self.work()
        self.assertEqual(["What is the plan for the switches?", "We replace them in May.", "How many are down now?",
                          LIVE, LIVE, "I will draft the order."], self.words())
        self._archive.close()
        self.assert_nowhere_on_disk("core-sw01")

    def test_a_command_that_fails_in_a_live_reads_turn_is_withheld(self) -> None:
        self.turn_on()
        for make in (ClaudeChat, CodexChat):
            with self.subTest(agent=make.agent):
                chat = make(self.root)
                chat.user("check it")
                chat.runs("knowitall2 source read librenms", "[knowitall2 live read: not kept] sw-core-01 down")
                chat.runs("ping sw-core-01", "Destination host unreachable", code=1)
                self.work()
                self.assertFalse([body for body in self.words() if "sw-core-01" in body])
                self._archive.close()
                self._archive = None
                self.assert_nowhere_on_disk("sw-core-01")

    def test_codex_and_the_sources_tool_are_live_reads_too(self) -> None:
        self.turn_on()
        chat = CodexChat(self.root)
        chat.user("How many are down?")
        chat.item({"type": "McpToolCall", "server": "knowitall2", "tool": "sources", "arguments": {},
                   "result": {"content": [{"type": "text", "text": "seven printers are out of toner today"}]}})
        chat.says("Seven printers.")
        chat.user("Order toner because seven printers are out of toner")
        self.work()
        self.assertEqual(["How many are down?", LIVE, LIVE], self.words())


class CaptureTests(HistoryCase):
    def test_words_another_agent_session_sent_are_marked_so(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root)
        chat.user("Build the thing", turnOrigin="host_synthetic")
        chat.user("Go on", hostSaysNotTyped=True)
        chat.user("A program's request", turnOrigin="sdk")
        chat.user("The app was quit, please continue", turnOrigin="auto_continuation")
        chat.user("My own words", turnOrigin="human")
        self.work()
        self.assertEqual([NOT_TYPED + "Build the thing", NOT_TYPED + "Go on", NOT_TYPED + "A program's request",
                          "My own words"], self.words())

    def test_what_the_user_sends_while_the_agent_works_is_read(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root)
        chat.user("Start with the walrus")
        chat.queues("Do the seal first")
        chat.queues([{"type": "text", "text": "and the otter"}, {"type": "image", "source": {}}])
        chat.queues("a peer's words", origin="peer", isMeta=True)
        chat.queues("a task ended", origin="task-notification", mode="task-notification")
        chat.user("Do the seal first")   # said again: never taken for a repeat of the log's
        self.work()
        self.assertEqual(["Start with the walrus", "Do the seal first", "and the otter", "Do the seal first"], self.words())
        session, _ = transcripts.read_session(chat.path)
        self.assertEqual(self.words(), [event.text for event in session.events])
        chat.queues("Don't record this chat.")
        self.work()
        self.assertEqual([], self.words())

    def test_text_is_screened_before_the_file_is_locked(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root)
        chat.user("first")
        locked, screen = [], conversation_store._screened

        def screened(entry):
            locked.append(self.archive.db.in_transaction)
            return screen(entry)

        with mock.patch.object(conversation_store, "_screened", side_effect=screened):
            self.work()
        self.assertEqual([False], locked)
        self.assertEqual(["first"], self.words())

    def test_turning_it_off_stops_a_pass_already_running(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root)
        chat.user("said before")
        before = conversation_settings.load()
        conversation_settings.save(conversation_settings.turned_off(before, now=NOW + timedelta(minutes=5)))
        conversation_work.capture(self.archive, self.store, before, conversation_work.PassReport(),
                                  deadline=time.monotonic() + 9, now=NOW)
        self.assertEqual([], self.words())

    def test_repeat_reads_write_nothing_and_new_messages_are_added(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root)
        chat.user("first")
        self.assertEqual(1, self.work().kept)
        self.assertEqual(0, self.work().read)
        before = self.archive.db.execute("SELECT id FROM entries").fetchall()[0][0]
        chat.says("second")
        self.assertEqual(1, self.work().read)
        self.assertEqual(["first", "second"], self.words())
        self.assertEqual(before, self.archive.db.execute("SELECT id FROM entries ORDER BY position").fetchall()[0][0])

    def test_a_line_still_being_written_waits_and_a_damaged_one_is_a_gap(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root)
        chat.user("first")
        with chat.path.open("ab") as stream:
            stream.write(b'{"type": "user", broken\n{"type":"user","message":{"content":"half')
        touched(chat.path, 3)
        self.work()
        self.assertEqual(["first"], self.words())
        self.assertEqual(1, self.archive.conversations()[0]["gaps"])
        with chat.path.open("ab") as stream:
            stream.write(b' a line"},"timestamp":"' + at(5).encode() + b'"}\n')
        touched(chat.path, 5)
        self.work()
        self.assertEqual(["first", "half a line"], self.words())

    def test_an_interrupted_write_leaves_neither_passages_nor_progress(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root)
        chat.user("first")
        self.work()
        chat.says("second")
        chat.says("third")
        add, calls = Archive._add, []

        def stop(*arguments):
            calls.append(1)
            if len(calls) == 2:
                raise sqlite3.OperationalError("the computer stopped")
            return add(*arguments)

        with mock.patch.object(Archive, "_add", staticmethod(stop)):
            self.assertEqual(1, self.work().unreadable)
        self.assertEqual(["first"], self.words())
        self.work()
        self.assertEqual(["first", "second", "third"], self.words())

    def test_a_rewritten_log_starts_a_branch_and_keeps_what_was_there(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root)
        first = chat.user("first")
        chat.says("the abandoned answer")
        self.work()
        chat.path.write_bytes(json.dumps({**first, "extra": 1}).encode() + b"\n")
        chat.says("another answer")
        self.work()
        self.assertEqual({"first", "the abandoned answer", "another answer"}, set(self.words()))
        self.assertEqual(3, len(self.words()))   # the shared start is kept once
        passage = self.archive.find("another answer")[0]
        self.assertEqual(["first", "another answer"], [row["body"] for row in self.archive.around(passage["id"])])

    def test_a_branch_shares_the_start_and_keeps_its_own_end(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root)
        chat.user("shared question")
        chat.says("shared answer")
        chat.says("only in the first")
        chat.branch(self.root, upto=2).says("only in the branch")
        self.work()
        self.assertEqual(4, len(self.words()))
        passage = self.archive.find("only in the branch")[0]
        self.assertEqual(["shared question", "shared answer", "only in the branch"],
                         [row["body"] for row in self.archive.around(passage["id"])])

    def test_one_chats_log_in_two_folders_is_told_apart(self) -> None:
        self.turn_on()
        one = ClaudeChat(self.root, "11111111-1111-4111-8111-111111111111")
        one.user("in the first folder")
        two = ClaudeChat(self.root, one.session, folder="C--work-other")
        two.user("in the second folder")
        self.work()
        self.assertEqual({"in the first folder", "in the second folder"}, set(self.words()))
        self.assertEqual(0, self.work().read)
        self.assertEqual(1, len(self.archive.conversations()))

    def test_compressing_and_archiving_a_codex_log_keeps_every_id(self) -> None:
        self.turn_on()
        chat = CodexChat(self.root)
        chat.user("check the share")
        self.work()
        before = self.archive.db.execute("SELECT id, body FROM entries").fetchall()
        plain = chat.path.read_bytes()
        packed = chat.home / "archived_sessions" / (chat.path.name + ".zst")
        packed.parent.mkdir()
        packed.write_bytes(b"\x28\xb5\x2f\xfd" + b"\x00" * 20)
        chat.path.unlink()
        with mock.patch.object(codex_store, "read_bytes", return_value=plain), \
                mock.patch.object(codex_store, "frame_size", return_value=len(plain)):
            self.work()
        self.assertEqual([tuple(row) for row in before],
                         [tuple(row) for row in self.archive.db.execute("SELECT id, body FROM entries")])

    def test_a_log_that_cannot_be_read_now_is_tried_again_and_the_others_go_on(self) -> None:
        self.turn_on()
        chat = CodexChat(self.root)
        chat.user("packed away")
        plain, packed = chat.path.read_bytes(), chat.path.with_name(chat.path.name + ".zst")
        chat.path.rename(packed)
        ClaudeChat(self.root).user("still readable")
        with mock.patch.object(codex_store, "frame_size", return_value=len(plain)), \
                mock.patch.object(codex_store, "decoder", return_value=None):
            report = self.work()
        self.assertEqual((1, 1), (report.kept, report.unreadable))
        with mock.patch.object(codex_store, "frame_size", return_value=len(plain)), \
                mock.patch.object(codex_store, "read_bytes", return_value=plain):
            self.assertEqual(1, self.work().kept)

    def test_a_pass_stops_at_its_time_and_the_next_goes_on(self) -> None:
        self.turn_on()
        for number in range(3):
            ClaudeChat(self.root).user(f"chat {number}")
        self.assertEqual(3, self.work(seconds=-1).waiting)
        self.assertEqual(3, self.work().kept)

    def test_a_second_process_leaves_the_work_to_the_first(self) -> None:
        self.turn_on()
        ClaudeChat(self.root).user("first")
        with conversation_work.RunLock(archive_path().parent / conversation_work.LOCK_NAME):
            self.assertIsNone(conversation_work.run(now=NOW))
        self.assertEqual(1, conversation_work.run(now=NOW).kept)

    def test_positions_and_points_name_the_same_place(self) -> None:
        for point in ("0:0", "5:3", "94000000:12", "7:1:receipt", "7:200000:failure", "7:1:failure"):
            self.assertEqual(point, point_at(order(point)))
        self.assertLess(order("7:1"), order("7:1:receipt"))
        self.assertLess(order("7:9:failure"), order("8:0"))


class FindingTests(HistoryCase):
    def test_search_finds_words_filters_and_treats_the_question_as_words_only(self) -> None:
        self.turn_on()
        ClaudeChat(self.root).user("Rotate the backup tapes on Friday")
        CodexChat(self.root).user("The tapes are in the café")
        self.work()
        self.assertEqual(1, len(self.archive.find("backup tapes")))
        self.assertEqual(2, len(self.archive.find("tapes")))
        self.assertEqual(1, len(self.archive.find("tapes", agent="codex")))
        self.assertEqual(1, len(self.archive.find("cafe")))
        self.assertEqual(2, len(self.archive.find("tapes unicorn")))   # none holds both: either
        self.assertEqual([], self.archive.find("tapes", since=at(9999)))
        for odd in ('"', "tapes OR NEAR(", "body:*", "'; DROP TABLE entries; --", "%"):
            self.archive.find(odd)
        self.assertEqual(2, len(self.words()))

    def test_a_project_sees_only_the_chats_that_worked_in_it(self) -> None:
        self.turn_on()
        for name in ("one", "two"):
            root = self.root / name
            (root / ".git" / "objects").mkdir(parents=True)
            (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
            ClaudeChat(self.root, folder=name, cwd=str(root)).user(f"lantern {name}")
        self.work()
        from knowitall2.identity import identify

        found = self.archive.find("lantern", project=identify(self.root / "one").id)
        self.assertEqual(["lantern one"], [item["excerpt"] for item in found])


class LimitTests(HistoryCase):
    def test_a_chat_quiet_for_longer_than_the_limit_goes_and_stays_gone(self) -> None:
        self.turn_on(keep_days=30)
        ClaudeChat(self.root).user("marmalade of long ago")
        self.work()
        later = NOW + timedelta(days=31)
        self.assertEqual(1, self.work(now=later).removed)
        self.assertEqual([], self.words())
        self.assertEqual(0, self.work(now=later).kept)
        self._archive.close()
        self.assert_nowhere_on_disk("marmalade")

    def test_over_the_size_limit_the_longest_quiet_go_first_and_are_not_brought_back(self) -> None:
        self.turn_on()
        for number in range(6):
            chat = ClaudeChat(self.root, start=number * 10)
            for part in range(4):
                chat.user(f"chat {number} part {part} " + " ".join(f"w{number}x{part}x{word}" for word in range(1500)))
        self.work()
        full = self.archive.bytes_used()
        self.assertGreater(self.archive.tidy(keep_days=365, max_bytes=full // 2, now=NOW), 0)
        left = {text.split(" part")[0] for text in self.words()}
        self.assertIn("chat 5", left)
        self.assertNotIn("chat 0", left)
        self.assertLessEqual(archive_path().stat().st_size, full * 0.6)   # the space went back to the disk
        self.assertEqual(0, self.work().read)

    def test_when_an_old_chat_goes_its_newer_branch_keeps_the_shared_start(self) -> None:
        self.turn_on(keep_days=30)
        chat = ClaudeChat(self.root)
        chat.user("shared question")
        chat.says("only in the first")
        branch = chat.branch(self.root, upto=1)
        self.work()
        branch.minute = 60 * 24 * 20
        branch.says("the branch goes on")
        self.work(now=NOW + timedelta(days=31))
        self.assertEqual(["shared question", "the branch goes on"], self.words())


if __name__ == "__main__":
    unittest.main()
