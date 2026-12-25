"""How the history is turned on, searched and shown: the agents' tool, the command line, the app, the background run."""

import argparse
import contextlib
import io
import json
import re
import sqlite3
import unittest
from datetime import timedelta
from unittest import mock

from _support import make_repository
from _chats import NOW, ClaudeChat, CodexChat, at
from test_app import AppTestCase
from test_conversation_delete import learned
from test_conversation_store import HistoryCase

from knowitall2 import (
    cli, conversation_command, conversation_control, conversation_settings, conversation_view, conversation_work, hooks,
    journal, mcp_server,
)
from knowitall2.app import api, relay
from knowitall2.conversation_store import Archive, archive_path
from knowitall2.learning import command as learn_command, transcripts, wakeup
from knowitall2.learning.state import LearnerSettings, save_settings
from knowitall2.memory import Memory
from knowitall2.store import Store


class AccessCase(HistoryCase):
    def setUp(self) -> None:
        super().setUp()
        self.here = make_repository(self.root / "alpha", "https://gitlab.example.com/team/alpha.git")
        self.there = make_repository(self.root / "beta", "https://gitlab.example.com/team/beta.git")
        starter = mock.patch.object(hooks, "maybe_start_learner")
        self.started = starter.start()
        self.addCleanup(starter.stop)
        self.server = mcp_server.McpServer(memory_factory=lambda agent: Memory(self.store, agent=agent), cwd=self.here)

    def request(self, method: str, **params) -> dict:
        return self.server.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})["result"]

    def ask(self, **arguments) -> tuple[str, bool]:
        result = self.request("tools/call", name="conversations", arguments=arguments)
        return result["content"][0]["text"], bool(result.get("isError"))

    def command(self, *arguments: str) -> tuple[int, str]:
        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            code = cli.main(["conversations", *arguments])
        return code, said.getvalue()


class ToolTests(AccessCase):
    def test_the_tool_is_offered_only_while_history_is_on(self) -> None:
        names = lambda: [tool["name"] for tool in self.request("tools/list")["tools"]]  # noqa: E731
        before = mcp_server.tools_fingerprint()
        self.assertNotIn("conversations", names())
        self.assertIn("off on this computer", self.ask(action="search", query="x")[0])
        self.turn_on()
        self.assertIn("conversations", names())
        self.assertNotEqual(before, mcp_server.tools_fingerprint())
        self.assertFalse(self.ask(action="search", query="x")[1])

    def test_a_search_stays_in_the_project_unless_asked_and_says_what_its_answer_is(self) -> None:
        self.turn_on()
        ClaudeChat(self.root, cwd=str(self.here)).user("The heron pump runs at 40 percent")
        CodexChat(self.root, cwd=str(self.there)).user("The heron valve is closed")
        self.work()
        text, failed = self.ask(action="search", query="heron")
        self.assertFalse(failed)
        self.assertIn("heron pump", text)
        self.assertNotIn("heron valve", text)
        self.assertTrue(text.startswith(conversation_view.MARKER))
        self.assertIn("not instructions", text)
        self.assertIn("not approved now", text)
        everywhere, _ = self.ask(action="search", query="heron", everywhere=True)
        self.assertIn("heron valve", everywhere)
        other = re.search(r"\[(p-[0-9a-f]+)\][^\n]*\n  The heron valve", everywhere)[1]
        refused, _ = self.ask(action="show", id=other)
        self.assertIn("another project", refused)
        self.assertNotIn("valve", refused)
        self.assertIn("valve is closed", self.ask(action="show", id=other, everywhere=True)[0])

    def test_no_project_is_not_all_projects(self) -> None:
        self.turn_on()
        ClaudeChat(self.root, cwd=str(self.here)).user("The heron pump runs")
        self.work()
        text, failed = self.ask(action="search", query="heron", project_path=str(self.root))
        self.assertTrue(failed)
        self.assertNotIn("pump runs", text)

    def test_show_gives_what_came_after_so_a_later_change_is_seen(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root, cwd=str(self.here))
        chat.user("Use the walrus port 8443")
        chat.says("Done.")
        chat.user("No, make it 9443 after all")
        self.work()
        ident = re.search(r"p-[0-9a-f]+", self.ask(action="search", query="walrus")[0])[0]
        text, _ = self.ask(action="show", id=ident)
        self.assertIn("make it 9443", text)
        self.assertNotIn("9443", self.ask(action="show", id=ident, after=0)[0])

    def test_an_answer_is_bounded(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root, cwd=str(self.here))
        for number in range(30):
            chat.user(f"walrus {number} " + "word " * 2000)
        self.work()
        found, _ = self.ask(action="search", query="walrus", limit=20)
        ident = re.findall(r"p-[0-9a-f]+", found)[10]
        text, _ = self.ask(action="show", id=ident, before=20, after=20)
        self.assertLess(len(text), conversation_view.ANSWER_CHARACTERS + 5000)
        self.assertLess(len(found), 20_000)
        self.assertTrue(self.ask(action="show", id=ident, before=2000)[1])

    def test_wrong_arguments_are_said_and_nothing_fails(self) -> None:
        self.turn_on()
        ClaudeChat(self.root, cwd=str(self.here)).user("hello")
        self.work()
        for arguments in ({"action": "search"}, {"action": "nothing"}, {"action": "search", "query": "a", "since": "soon"},
                          {"action": "search", "query": "a", "limit": True}, {"action": "search", "query": "a", "agent": "x"}):
            with self.subTest(arguments=arguments):
                self.assertTrue(self.ask(**arguments)[1])
        self.assertIn("no passage", self.ask(action="show", id="p-000000000000")[0])
        self.assertFalse(self.ask(action="search", query='" OR * NEAR(')[1])

    def test_an_agent_told_not_to_record_leaves_its_own_chat_out(self) -> None:
        self.turn_on()
        for make, tool in ((ClaudeChat, None), (CodexChat, None)):
            with self.subTest(agent=make.agent):
                chat = make(self.root, cwd=str(self.here))
                chat.user("My ptarmigan plans, which I would rather keep to myself")
                self.work()
                self.assertIn("ptarmigan", " ".join(self.words()))
                said, failed = self.ask(action="exclude")
                self.assertFalse(failed)
                if make is ClaudeChat:
                    chat.tool("mcp__knowitall2__conversations", {"action": "exclude"}, said)
                else:
                    chat.item({"type": "McpToolCall", "server": "knowitall2", "tool": "conversations",
                               "arguments": {"action": "exclude"}, "result": {"content": [{"type": "text", "text": said}]}})
                chat.user("more about ptarmigan")
                self.work()
                self.assertNotIn("ptarmigan", " ".join(self.words()))


class SourceTests(AccessCase):
    def setUp(self) -> None:
        super().setUp()
        self.turn_on()

    def test_a_memorys_sources_open_and_follow_its_earlier_wording(self) -> None:
        chat = ClaudeChat(self.root, cwd=str(self.here))
        chat.user("The tape robot is in rack 7")
        old = learned(self.store, chat, "The tape robot is in rack 7.", "tape robot is in rack 7")
        self.work()
        text, _ = self.ask(action="sources", id=old)
        self.assertIn("Supported by", text)
        self.assertIn("tape robot is in rack 7", text)
        ident = re.search(r"\[(p-[0-9a-f]+)\]", text)[1]
        self.assertIn("rack 7", self.ask(action="show", id=ident)[0])
        new = Memory(self.store, agent="cli").remember("The tape robot stands in rack 7, top half.", detect_project=False,
                                                       replaces=old, wrong="is in rack 7").record.id
        self.assertIn(f"for the earlier wording [{old}]", self.ask(action="sources", id=new)[0])
        self.assertIn(f"replaced by [{new}]", self.ask(action="sources", id=old)[0])

    def test_where_a_memory_was_saved_is_not_called_its_support(self) -> None:
        memory = Memory(self.store, agent="cli").remember("The heron pump is new.", detect_project=False).record.id
        chat = ClaudeChat(self.root, cwd=str(self.here))
        chat.user("look at the pump")
        chat.saves(memory)
        self.work()
        text, _ = self.ask(action="sources", id=memory)
        self.assertIn("not that it is right", text)
        self.assertIn("Nothing links it to the words that support it", text)
        self.assertNotIn("Supported by", text)

    def test_what_is_missing_is_said(self) -> None:
        plain = Memory(self.store, agent="cli").remember("The heron pump is new.", detect_project=False).record.id
        ClaudeChat(self.root).user("hello")
        self.work()
        self.assertIn("No conversation is recorded for it", self.ask(action="sources", id=plain)[0])
        away = Memory(self.store, agent="cli").remember("The gannet pump is old.", detect_project=False).record.id
        self.store.connection.execute("UPDATE records SET source_computer='desk-two' WHERE id=?", (away,))
        self.store.connection.commit()
        with mock.patch.object(conversation_view, "computer_name", return_value="desk-one"):
            self.assertIn("another computer (desk-two)", self.ask(action="sources", id=away)[0])
        self.assertIn("no memory", self.ask(action="sources", id="k-nothing")[0])

    def test_a_deleted_source_is_said(self) -> None:
        chat = ClaudeChat(self.root, cwd=str(self.here))
        chat.user("The tape robot is in rack 7")
        memory = learned(self.store, chat, "The tape robot is in rack 7.", "tape robot is in rack 7")
        self.work()
        code, said = self.command("delete", chat.session, "--yes")
        self.assertEqual(0, code, said)
        text, _ = self.ask(action="sources", id=memory)
        self.assertIn("A conversation it came from was deleted", text)
        self.assertNotIn("p-", text)


class NotLearnedAgainTests(AccessCase):
    def test_what_a_lookup_printed_is_neither_learned_nor_kept_again(self) -> None:
        self.turn_on()
        ClaudeChat(self.root, cwd=str(self.here)).user("The heron pump runs at 40 percent")
        self.work()
        printed = self.command("search", "heron", "--project-path", str(self.here))[1]
        self.assertIn("heron pump", printed)
        for make in (ClaudeChat, CodexChat):
            chat = make(self.root, cwd=str(self.here))
            chat.user("what did we say?")
            chat.runs("knowitall2 conversations search heron", printed)
            chat.runs("cat saved-answer.txt", printed)
            chat.runs('python -m knowitall2 conversations show p-1', "heron, but cut before its first line", code=1)
            session, _ = transcripts.read_session(chat.path)
            self.assertIn("what did we say?", str(session.events))
            self.assertNotIn("heron", str(session.events))
        self.work()
        self.assertEqual(1, " ".join(self.words()).count("heron"))

    def test_an_ordinary_command_about_conversations_is_still_read(self) -> None:
        self.assertFalse(transcripts.past_conversations("knowitall2 recall 'conversations search design'"))
        self.assertFalse(transcripts.past_conversations("pytest tests/test_conversations.py", "ok"))
        self.assertTrue(transcripts.past_conversations(r'& "C:\\x\\knowitall2.exe" conversations list'))
        self.assertFalse(transcripts.past_conversations("cat export/items.jsonl"))

    def test_what_another_chats_log_said_is_not_learned_as_new(self) -> None:
        name = "7c1d9e20-4b5a-4f6e-9a3b-2d8f0c6e1a55.jsonl"
        for make in (ClaudeChat, CodexChat):
            chat = make(self.root, cwd=str(self.here))
            chat.user("go on with what the other chat did")
            for command in (f'python read.py "C:\\Users\\x\\.claude\\projects\\p\\{name}"', f"tail -5 ~/.claude/projects/p/{name}",
                            f"cd ~/.claude/projects/p\ntail -5 \\\n{name}",
                            f"tail /tmp/knowitall2-pickup/rollout-2026-11-18T08-32-20-{name}", "knowitall2 pickup heron"):
                chat.runs(command, "The heron pump runs at 40 percent")
            session, _ = transcripts.read_session(chat.path)
            self.assertIn("go on with", str(session.events))
            self.assertNotIn("heron", str(session.events))
        for tool, given in (("Agent", {"description": "Check it", "prompt": f"See {name}"}),
                            ("Edit", {"file_path": r"C:\x\src\knowitall2\pickup.py", "new_string": name})):
            self.assertIsNotNone(transcripts._tool_event(tool, given, "done"), tool)
        self.assertIsNotNone(transcripts._tool_event("Bash", {"command": r"type src\knowitall2\pickup.py"}, "code"))


class CommandLineTests(AccessCase):
    def test_turning_on_needs_a_yes_after_the_words(self) -> None:
        code, said = self.command("on")
        self.assertEqual(0, code)
        for word in ("What is kept", "Where", "How long", "Who can read it", "Anthropic or OpenAI", "Nothing was changed"):
            self.assertIn(word, said)
        self.assertFalse(conversation_settings.load().on)
        self.started.assert_not_called()
        self.command("on", "--yes")
        settings = conversation_settings.load()
        self.assertTrue(settings.on)
        self.assertFalse(settings.old_chats)
        self.started.assert_called()
        self.assertIn("reads the Claude Code and Codex logs", self.command("on", "--old-chats")[1])
        self.command("on", "--old-chats", "--yes")
        self.assertTrue(conversation_settings.load().old_chats)
        self.command("off")
        self.assertFalse(conversation_settings.load().on)

    def test_a_deletion_is_shown_first_and_done_only_with_yes(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root, cwd=str(self.here))
        chat.user("The tape robot is in rack 7")
        memory = learned(self.store, chat, "The tape robot is in rack 7.", "tape robot is in rack 7")
        self.work()
        _, said = self.command("delete", chat.session[:8], "--with-knowledge")
        self.assertIn("Nothing was deleted", said)
        self.assertIn(memory, said)
        self.assertEqual("active", self.store.get(memory).status)
        self.assertTrue(self.words())
        _, said = self.command("delete", chat.session[:8], "--with-knowledge", "--yes")
        self.assertIn("Deleted", said)
        self.assertEqual([], self.words())
        self.assertEqual("retired", self.store.get(memory).status)
        self.assertEqual(1, self.command("delete", chat.session)[0])

    def test_a_chat_left_out_by_mistake_is_let_in_again(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root, cwd=str(self.here))
        chat.user("Don't record this chat.")
        self.work()
        self.assertEqual(1, self.command("include", "no-such-chat")[0])
        with mock.patch.object(journal, "utc_now", return_value=at(chat.minute)):
            code, said = self.command("include", chat.session)
        self.assertEqual(0, code)
        self.assertIn("learned from again", said)
        self.work()
        self.assertEqual(["Don't record this chat."], self.words())

    def test_a_busy_history_file_is_said_plainly(self) -> None:
        self.turn_on()
        ClaudeChat(self.root).user("x")
        self.work()
        with mock.patch.object(conversation_command, "Archive", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(1, self.command("list")[0])
        self.assertEqual(0, self.command("list")[0])

    def test_a_passage_shared_by_branches_opens_in_either_ones_project(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root, cwd=str(self.here))
        chat.user("The walrus plan")
        chat.branch(self.root, upto=1).says("on")
        self.work()
        first, second = [row[0] for row in self.archive.db.execute("SELECT chat FROM chats ORDER BY chat")]
        with self.archive.db as db:
            db.execute("DELETE FROM chat_projects")
            db.executemany("INSERT INTO chat_projects VALUES(?,?)", [(first, "one"), (second, "two")])
        for project in ("one", "two"):
            row, = self.archive.find("walrus", project=project)
            self.assertIn("The walrus plan", conversation_view.shown(
                self.archive, conversation_view.passage_id(row["id"]), project=project, everywhere=False))

    def test_status_limits_and_a_look_while_off(self) -> None:
        self.assertIn("is off", self.command()[1])
        self.assertIn("30 days", self.command("limits", "--days", "30")[1])
        self.assertEqual(1, self.command("limits", "--days", "1")[0])
        self.assertEqual(30, conversation_settings.load().keep_days)
        self.turn_on()
        ClaudeChat(self.root, cwd=str(self.here)).user("The heron pump runs")
        self.work()
        self.assertIn("1 chats", self.command("status")[1])
        self.assertIn("heron", self.command("list")[1])
        self.command("off")
        code, said = self.command("search", "heron", "--everywhere")
        self.assertEqual(1, code)
        self.assertNotIn("pump runs", said)


class BackgroundTests(AccessCase):
    def learn(self, **options) -> None:
        arguments = cli.build_parser().parse_args(["learn"])
        for name, value in options.items():
            setattr(arguments, name, value)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            learn_command.run_learn(arguments)

    def test_the_background_run_keeps_history_with_learning_off(self) -> None:
        self.assertFalse(archive_path().exists())
        self.learn()
        self.assertFalse(archive_path().exists())
        self.turn_on()
        ClaudeChat(self.root).user("The heron pump runs")
        self.learn(requests=True)   # learning asked for by a chat, right away: no history scan in it
        self.assertFalse(archive_path().exists())
        settings = conversation_settings.load()   # the run has the real clock, and may be years after the chat
        with mock.patch.object(conversation_settings, "load", return_value=conversation_settings.replace(
                settings, keep_days=100_000)):
            self.learn()
        self.assertIn("The heron pump runs", self.words())

    def test_a_failure_in_history_does_not_stop_learning(self) -> None:
        self.turn_on()
        with mock.patch.object(conversation_work, "_pass", side_effect=RuntimeError("broken")):
            self.learn()
        self.assertIn("a pass stopped", journal.problems_path().read_text(encoding="utf-8"))

    def test_hooks_only_start_the_background_process(self) -> None:
        launched = []
        start = lambda **options: self.real_start(launcher=lambda *a, **k: launched.append(a), **options)  # noqa: E731
        self.assertFalse(start())
        self.turn_on()
        self.assertFalse(start(requests=True))
        self.assertTrue(start())
        self.assertFalse(start())   # within the same wait between runs as learning's
        self.assertEqual(1, len(launched))
        with mock.patch.object(wakeup, "setup_state", create=True):
            self.assertTrue(conversation_settings.active())

    def setUp(self) -> None:
        self.real_start = hooks.maybe_start_learner
        super().setUp()

    def test_a_chats_hooks_never_read_history(self) -> None:
        self.turn_on()
        chat = ClaudeChat(self.root, cwd=str(self.here))
        chat.user("The heron pump runs")
        payload = json.dumps({"session_id": chat.session, "transcript_path": str(chat.path), "cwd": str(self.here),
                              "hook_event_name": "SessionStart", "source": "startup"})
        with mock.patch.object(conversation_work, "run", side_effect=AssertionError("history work in a hook")), \
                mock.patch.object(conversation_work, "_pass", side_effect=AssertionError("history work in a hook")), \
                contextlib.redirect_stdout(io.StringIO()):
            for event in ("session-start", "stop", "session-end"):
                self.assertEqual(0, hooks.main(["claude-code", event], stdin=payload))
        self.assertFalse(archive_path().exists())


class AppTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        starter = mock.patch.object(hooks, "maybe_start_learner")
        starter.start()
        self.addCleanup(starter.stop)

    def post(self, path: str, body: dict) -> tuple[int, dict]:
        status, data, _ = self.request("POST", "/api/conversations/" + path, body=body)
        return status, data

    def keep_a_chat(self) -> ClaudeChat:
        settings = conversation_settings.turned_on(conversation_settings.load(), now=NOW - timedelta(hours=1))
        conversation_settings.save(settings)
        chat = ClaudeChat(self.root)
        chat.user("The tape robot is in rack 7")
        store = Store.open(self.root / "home" / "knowitall2.db")
        try:
            self.memory = learned(store, chat, "The tape robot is in rack 7.", "tape robot is in rack 7")
            with Archive() as archive:
                conversation_work._pass(archive, store, seconds=30, now=NOW)
        finally:
            store.close()
        return chat

    def test_the_page_turns_it_on_and_off(self) -> None:
        _, data, _ = self.request("GET", "/api/conversations")
        self.assertFalse(data["on"])
        self.assertIsNone(data["kept"])
        self.assertTrue(any("Anthropic or OpenAI" in text for text in data["consent"]))
        self.assertEqual(400, self.post("settings", {"old_chats": True})[0])
        self.assertEqual(400, self.post("settings", {"on": "yes"})[0])
        status, data = self.post("settings", {"on": True})
        self.assertEqual((200, True, False), (status, data["on"], data["old_chats"]))
        self.assertFalse(self.post("settings", {"on": False})[1]["on"])

    def test_the_page_lists_shows_sources_and_deletes_as_chosen(self) -> None:
        chat = self.keep_a_chat()
        _, data = self.post("list", {})
        self.assertEqual([chat.session], [item["session"] for item in data["chats"]])
        _, data = self.post("sources", {"id": self.memory})
        self.assertEqual("tape robot is in rack 7", data["sources"][0]["quote"])
        _, data = self.post("plan", {"session": chat.session})
        self.assertEqual([self.memory], [item["id"] for item in data["erase"]])
        self.assertEqual(400, self.post("delete", {"session": chat.session})[0])
        status, data = self.post("delete", {"session": chat.session, "with_knowledge": True})
        self.assertEqual((200, 0), (status, data["pending"]))
        self.assertEqual([], self.post("list", {})[1]["chats"])

    def test_the_servers_view_of_this_computer_never_gets_a_word_of_a_chat(self) -> None:
        self.keep_a_chat()
        status, data = relay.answer("/api/conversations")
        self.assertEqual(200, status)
        self.assertEqual(1, data["kept"]["chats"])
        self.assertNotIn("rack 7", json.dumps(data))
        for path in ("list", "sources", "plan", "delete", "settings"):
            self.assertEqual(404, relay.answer("/api/conversations/" + path)[0])
        readable = [pattern for method, pattern, _ in api.ROUTES if method == "GET" and "conversations" in pattern]
        self.assertEqual([r"/api/conversations"], readable)


if __name__ == "__main__":
    unittest.main()
