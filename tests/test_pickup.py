"""Picking up another chat's unfinished work (docs/resumable-tasks-design.md)."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import _support  # noqa: F401  (puts src on the path and keeps tests out of the real data home)
import _pickup_example as example

from knowitall2 import pickup
from knowitall2.identity import identify
from knowitall2.learning import codex_store
from knowitall2.mcp_server import TOOLS
from knowitall2.memory import MemoryInputError


class PickupTest(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(holder.cleanup)
        self.base = Path(holder.name).resolve()
        self.state = self.base / "state"
        self.repository, self.logs = example.build(self.base)
        patch = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.logs),
                                             "CODEX_HOME": str(self.base / "codex")})
        patch.start()
        self.addCleanup(patch.stop)
        self.project = identify(self.repository)

    def opened(self, session: str = example.SESSION) -> str:
        return pickup.open_chat(pickup.find_chat(self.project, self.state, session))

    def listed(self, **more: object) -> str:
        return pickup.list_chats(self.project, self.state, **more)

    def log(self, session: str, *, hours_ago: float = 1, folder: Path | None = None, **more: object) -> example.Log:
        return example.Log(folder or self.repository, session,
                           datetime.now(timezone.utc) - timedelta(hours=hours_ago), **more)

    def codex_log(self, session: str, items: list[dict], *extra: dict, hours_ago: float = 1) -> None:
        at = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z")
        records = [{"type": "session_meta", "payload": {"id": session, "cwd": str(self.repository), "source": "vscode",
                                                        "git": {"branch": "codex/sort"}}},
                   *({"type": "event_msg", "payload": {"type": "item_completed", "item": item}} for item in items),
                   *({"type": "event_msg", "payload": payload} for payload in extra)]
        path = self.base / "codex" / "sessions" / "2026" / "12" / "23" / f"rollout-2026-12-23T10-00-00-{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps({"timestamp": at, **record}) + "\n" for record in records), encoding="utf-8")


class FindingIt(PickupTest):
    def test_by_the_users_words_and_never_ones_own(self) -> None:
        log = self.log("77777777-0000-4000-8000-000000000001", branch="main")
        log.user("Rename the title column.")
        log.write(self.logs)
        found = self.listed(words="spreadsheet export")
        self.assertIn(f"{example.SESSION} | Claude Code", found)
        self.assertNotIn("77777777", found)

    def test_the_chat_that_asks_is_never_offered_as_the_best_match(self) -> None:
        asked = "Can you pick up the spreadsheet export for my notes?"
        asking = self.log("77777777-0000-4000-8000-000000000015", hours_ago=0.02)
        asking.user(asked)
        asking.write(self.logs)
        self.assertNotIn(asking.session, self.listed(words=asked, caller="claude-code", own=asking.session))
        guessed = self.listed(words=asked, caller="claude-code")   # when the app does not say which chat is asking
        self.assertRegex(guessed, rf"(?s)\n- {example.SESSION}.*\n- {asking.session}.*perhaps this very chat")
        asking.says("Done.")   # the same id, cleared by the user: no longer at work, and what "my last chat" means
        asking.write(self.logs)
        self.assertIn(asking.session, self.listed(caller="claude-code", own=asking.session))
        later = self.log("77777777-0000-4000-8000-000000000016", hours_ago=0.02)   # the asking chat, once cleared
        later.user(asked)
        later.write(self.logs)
        found = self.listed(words=asked, caller="claude-code", own=asking.session)
        self.assertRegex(found, rf"(?s)\n- {example.SESSION}.*\n- {later.session}[^\n]*perhaps this very chat")
        (self.logs / "projects" / "example" / f"{later.session}.jsonl").unlink()
        asking.user("Go on.")
        asking.limit()
        asking.write(self.logs)
        self.assertNotIn("perhaps this very chat", self.listed(caller="claude-code"))

    def test_a_claude_log_that_cannot_be_opened_is_counted_too(self) -> None:
        real = Path.open

        def refused(path: Path, *how: object, **more: object) -> object:
            if path.name == f"{example.SESSION}.jsonl":
                raise PermissionError("locked")
            return real(path, *how, **more)

        with mock.patch.object(Path, "open", refused):
            self.assertIn("(1 chats were not read", self.listed())
            with self.assertRaisesRegex(OSError, "locked"):
                self.opened()

    def test_a_whole_sentence_finds_the_chat_that_holds_its_rare_words(self) -> None:
        for number in range(3):
            log = self.log(f"77777777-0000-4000-8000-00000000001{number}", hours_ago=0.5)
            log.user("Can you pick up my last chat with the other agent? It ran out before we were able to continue.")
            log.write(self.logs)
        found = self.listed(words="Can you pick up the last chat on the "
                                  "spreadsheets export? It ran out before we were able to continue.")
        self.assertRegex(found, r"\A.*\n- 7c1d9e20")

    def test_the_last_chat_of_one_agent(self) -> None:
        self.codex_log("66666666-0000-4000-8000-000000000003",
                       [{"type": "UserMessage", "content": [{"type": "text", "text": "Sort it."}]}])
        found = self.listed(agent="codex")
        self.assertIn("66666666-0000-4000-8000-000000000003 | Codex", found)
        self.assertNotIn("7c1d9e20", found)

    def test_newest_by_its_last_message_not_by_its_files_time(self) -> None:
        old = self.log("77777777-0000-4000-8000-000000000002", hours_ago=24 * 20)
        old.user("An export from long ago.")
        old.write(self.logs)   # the file is written now
        self.assertNotIn("long ago", self.listed())
        self.assertIn("long ago", self.listed(days=30))

    def test_it_says_when_chats_were_not_read(self) -> None:
        with mock.patch.object(pickup, "LIST_SECONDS", -1):
            self.assertIn("(1 chats were not read", self.listed())

    def test_a_codex_log_that_could_not_be_read_yet_is_looked_at_again(self) -> None:
        session = "66666666-0000-4000-8000-000000000002"
        self.codex_log(session, [{"type": "UserMessage", "content": [{"type": "text", "text": "Sort it."}]}])
        path = next((self.base / "codex").rglob("*.jsonl"))
        whole = path.read_bytes()
        path.write_bytes(b"")
        self.assertNotIn("Sort it.", self.listed())
        path.write_bytes(whole)
        self.assertIn("Sort it.", self.listed())

    def test_codexs_own_list_says_where_a_chat_was_without_opening_its_log(self) -> None:
        session = "66666666-0000-4000-8000-000000000007"
        self.codex_log(session, [{"type": "UserMessage", "content": [{"type": "text", "text": "Sort it."}]}])
        self.codex_log(session[:-1] + "8",
                       [{"type": "UserMessage", "content": [{"type": "text", "text": "By a program."}]}])
        with contextlib.closing(sqlite3.connect(self.base / "codex" / "state_7.sqlite")) as index:
            index.execute("PRAGMA journal_mode=WAL")   # as Codex keeps it
            index.execute("CREATE TABLE threads (id TEXT, cwd TEXT, source TEXT, git_origin_url TEXT)")
            index.executemany("INSERT INTO threads VALUES (?, ?, ?, NULL)", [
                (session, ("\\\\?\\" if os.name == "nt" else "") + str(self.repository), "vscode"),
                (session[:-1] + "8", str(self.repository), "exec")])
            index.commit()
        with mock.patch.object(pickup.transcripts, "_codex_meta", wraps=pickup.transcripts._codex_meta) as opened:
            found = self.listed(agent="codex")
        self.assertIn("Sort it.", found)
        self.assertNotIn("By a program.", found)
        self.assertEqual(opened.call_count, 1)   # only to read the chat that is shown
        self.assertEqual({path.name for path in (self.base / "codex").iterdir()}, {"sessions", "state_7.sqlite"})

    @unittest.skipUnless(os.name == "nt", "only Windows has the long spelling")
    def test_a_folder_in_the_long_spelling_is_the_same_project(self) -> None:
        plain = self.base / "plain"   # without a remote, a project is known by its folder
        plain.mkdir()
        example.git(plain, "init", "-q")
        session = "66666666-0000-4000-8000-000000000017"
        self.repository = Path("\\\\?\\" + str(plain))
        self.codex_log(session, [{"type": "UserMessage", "content": [{"type": "text", "text": "Sort it."}]}])
        self.project = identify(plain)
        self.assertIn(session, self.listed())

    def test_a_helper_agents_records_say_nothing_about_the_chat(self) -> None:
        log = self.log("77777777-0000-4000-8000-000000000014", hours_ago=5)
        log.user("Tidy the shelf names.")
        log.says("Done.")
        log.at += timedelta(hours=3)
        log.tool("Bash", {"command": "ls"}, "helper")
        for record in log.records[-2:]:
            record["isSidechain"] = True
        log.write(self.logs)
        self.assertRegex(self.listed(), f"{log.session} .*last active 5 hours ago .*ended with a message")

    def test_finding_where_codex_chats_were_ends_in_time_and_says_so(self) -> None:
        self.codex_log("66666666-0000-4000-8000-000000000009",
                       [{"type": "UserMessage", "content": [{"type": "text", "text": "Sort it."}]}])
        (self.base / "codex" / "state_7.sqlite").write_bytes(b"not a database")
        with mock.patch.object(pickup, "LIST_SECONDS", -1):
            self.assertIn("(2 chats were not read", self.listed())
        self.assertIn("Sort it.", self.listed())

    def test_another_projects_chat_is_neither_listed_nor_opened(self) -> None:
        other = _support.make_repository(self.base / "other", "https://git.example.invalid/example/other.git")
        log = self.log("88888888-0000-4000-8000-000000000001", folder=other)
        log.user("Export something else.")
        log.write(self.logs)
        self.assertNotIn("88888888", self.listed(words="export"))
        with self.assertRaises(LookupError):
            pickup.find_chat(self.project, self.state, "88888888")

    def test_words_sent_while_the_agent_worked_are_found_and_another_agents_are_not_called_the_users(self) -> None:
        log = self.log("77777777-0000-4000-8000-000000000003")
        log.user("Tidy the shelf names.", origin="peer")
        log.queued("Also mind the umlauts.")
        log.queued("Zebra crossing report.", origin="peer")
        log.write(self.logs)
        self.assertIn('Last, another agent: "Zebra crossing report."', self.listed())
        found = self.listed(words="umlauts")
        self.assertIn("77777777", found)
        self.assertIn('Another agent asked: "Tidy the shelf names."', found)
        self.assertIn("77777777", self.listed(words="zebra"))

    def test_a_secret_in_a_message_is_not_shown(self) -> None:
        log = self.log("77777777-0000-4000-8000-000000000004")
        log.user("Umlauts: the password is hunter2-Correct-Horse! and so on.")
        log.write(self.logs)
        self.assertNotIn("hunter2", self.listed(words="umlauts"))

    def test_the_users_answers_to_questions_are_the_users_words(self) -> None:
        log = self.log("77777777-0000-4000-8000-000000000011")
        log.user("Tidy the shelf names.")
        log.tool("AskUserQuestion", {}, "answered")
        log.records[-1]["toolUseResult"] = {"questions": [], "answers": {"Which order?": "Alphabetical, please"}}
        log.write(self.logs)
        reply = json.dumps([{"question": "May I restart it?", "answer": "Only after midnight"}])
        self.codex_log("66666666-0000-4000-8000-000000000011", [
            {"type": "UserMessage", "content": [{"type": "text", "text": "Update it."}]},
            {"type": "UserMessage", "content": [{"type": "text", "text": (
                f"<send_user_message_question_reply>\n{reply}\n</send_user_message_question_reply>")}]}])
        found = self.listed()
        self.assertIn('Last, the user: "(asked: Which order?) Alphabetical, please"', found)
        self.assertIn('Last, the user: "(asked: May I restart it?) Only after midnight"', found)

    def test_the_apps_notes_are_no_messages_and_a_schedule_is_called_one(self) -> None:
        log = self.log("77777777-0000-4000-8000-000000000012")
        log.user('<scheduled-task name="tidy" file="x">\nTidy the shelves weekly.\n</scheduled-task>',
                 origin="scheduled")
        log.user("<side-sessions-event>\nA session ended.\n</side-sessions-event>", origin="host_synthetic")
        log.write(self.logs)
        found = self.listed()
        self.assertIn('A schedule asked: "Tidy the shelves weekly."', found)
        self.assertNotIn("side-sessions-event", found)
        self.assertIn("a schedule started it", self.opened(log.session))

    def test_a_chat_whose_log_cannot_be_opened_is_counted_and_the_reason_given(self) -> None:
        session = "66666666-0000-4000-8000-000000000012"
        self.codex_log(session, [{"type": "UserMessage", "content": [{"type": "text", "text": "Sort it."}]}])
        plain = next((self.base / "codex").rglob("*.jsonl"))
        plain.rename(plain.with_name(plain.name + ".zst"))
        nothing = codex_store.UnreadableLog("no zstd decoder is available")
        with mock.patch.object(codex_store, "read_bytes", side_effect=nothing):
            self.assertIn("(1 chats were not read", self.listed())
            with self.assertRaisesRegex(OSError, "no zstd decoder"):
                self.opened(session)

    @unittest.skipUnless(os.name == "nt", "only Windows limits a path's length")
    def test_a_log_with_a_very_long_path_is_read(self) -> None:
        log = self.log("77777777-0000-4000-8000-000000000013")
        log.user("Buried deep.")
        short = log.write(self.logs)
        parent = short.parent.parent
        deep = parent / ("d" * (235 - len(str(parent))))   # the folder can still be listed, its log not opened
        deep.mkdir()
        os.replace(short, "\\\\?\\" + str(deep / short.name))
        self.assertIn("Buried deep.", self.listed())
        self.assertTrue(Path(self.opened(log.session).splitlines()[1]).is_file())

    def test_a_codex_chat_is_at_work_until_its_turn_ends(self) -> None:
        session = "66666666-0000-4000-8000-000000000013"
        said = [{"type": "UserMessage", "content": [{"type": "text", "text": "Sort it."}]},
                {"type": "AgentMessage", "content": [{"type": "Text", "text": "I will look first."}]}]
        self.codex_log(session, said)
        self.assertIn("still working", self.listed(agent="codex"))
        self.codex_log(session, said, {"type": "task_complete", "last_agent_message": "I hit no usage limit."})
        self.assertIn("ended with a message to the user", self.listed(agent="codex"))
        self.codex_log(session, said, {"type": "error", "message": "try again"},
                       {"type": "task_complete", "last_agent_message": "Done."})
        self.assertIn("ended with a message to the user", self.listed(agent="codex"))

    def test_why_it_stopped(self) -> None:
        self.assertIn("stopped because it reached a usage limit", self.listed())
        session = "66666666-0000-4000-8000-000000000004"
        self.codex_log(
            session, [{"type": "UserMessage", "content": [{"type": "text", "text": "Sort it."}]}],
            {"type": "task_complete", "last_agent_message": None, "error": {
                "message": "You've hit your usage limit.", "codex_error_info": "usage_limit_exceeded"}},
            {"type": "item_completed", "item": {
                "type": "CommandExecution", "command": ["pwsh", "-Command", "python export.py"], "exit_code": 0,
                "aggregated_output": "done", "cwd": str(self.repository)}})
        self.assertRegex(self.listed(agent="codex"), f"{session} .* reached a usage limit")   # the command ended later
        self.codex_log("66666666-0000-4000-8000-000000000005", [
            {"type": "UserMessage", "content": [{"type": "text", "text": "Sort it."}]}],
            {"type": "turn_aborted", "reason": "interrupted"})
        self.assertIn("because the user interrupted it", self.opened("66666666-0000-4000-8000-000000000005"))


class OpeningIt(PickupTest):
    def test_it_names_the_log_the_branch_and_what_an_old_approval_is_worth(self) -> None:
        text = self.opened()
        self.assertIn(f"Claude Code chat {example.SESSION}", text)   # eight characters do not tell Codex chats apart
        path = Path(text.splitlines()[1])
        self.assertEqual(path, next(self.logs.rglob(f"{example.SESSION}.jsonl")))
        for expected in (example.BRANCH, "queued_command", "ask again before anything", "tell the user in a few lines"):
            self.assertIn(expected, text)
        self.assertNotIn(example.WORDS[0], text)

    def test_a_compressed_codex_log_is_unpacked_and_an_old_copy_removed(self) -> None:
        session = "66666666-0000-4000-8000-000000000006"
        self.codex_log(session, [{"type": "UserMessage", "content": [{"type": "text", "text": "Sort it."}]}])
        plain = next((self.base / "codex").rglob("*.jsonl"))
        whole = plain.read_bytes()
        plain.rename(plain.with_name(plain.name + ".zst"))
        with mock.patch.object(pickup.tempfile, "gettempdir", return_value=str(self.base / "temporary")):
            folder = pickup._copies()   # outside Windows it is named after the user
        folder.mkdir(parents=True, mode=0o700)
        old = folder / "rollout-2026-01-01T00-00-00-old.jsonl"
        old.write_text("{}", encoding="utf-8")
        os.utime(old, (0, 0))
        with mock.patch.object(pickup.tempfile, "gettempdir", return_value=str(self.base / "temporary")), \
                mock.patch.object(codex_store, "read_bytes", return_value=whole):
            text = self.opened(session)
        copy = Path(text.splitlines()[1])
        self.assertEqual((copy.parent, copy.read_bytes()), (folder, whole))
        self.assertIn("unpacked for a day", text)
        self.assertFalse(old.exists())
        self.assertEqual(list(folder.iterdir()), [copy])

    def test_a_copy_is_whole_or_not_there(self) -> None:
        session = "66666666-0000-4000-8000-000000000014"
        self.codex_log(session, [{"type": "UserMessage", "content": [{"type": "text", "text": "Sort it."}]}])
        plain = next((self.base / "codex").rglob("*.jsonl"))
        whole = plain.read_bytes()
        plain.rename(plain.with_name(plain.name + ".zst"))
        temporary = self.base / "temporary"
        temporary.mkdir()
        with mock.patch.object(pickup.tempfile, "gettempdir", return_value=str(temporary)), \
                mock.patch.object(codex_store, "read_bytes", return_value=whole):
            with mock.patch.object(pickup.os, "replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
                self.opened(session)
            self.assertEqual([path for path in temporary.rglob("*") if path.is_file()], [])
            copy = Path(self.opened(session).splitlines()[1])
            with mock.patch.object(Path, "write_bytes", side_effect=AssertionError("written again")):
                self.assertEqual(Path(self.opened(session).splitlines()[1]), copy)

    def test_it_says_so_when_the_user_typed_nothing(self) -> None:
        log = self.log("77777777-0000-4000-8000-000000000005")
        log.user("Do the export.", origin="peer")
        log.write(self.logs)
        self.assertIn("The user typed nothing in it", self.opened(log.session))
        self.assertNotIn("The user typed nothing in it", self.opened())

    def test_a_chat_that_may_still_be_working_is_marked(self) -> None:
        log = self.log("77777777-0000-4000-8000-000000000006", hours_ago=0.01)
        log.user("Do the export.")
        log.write(self.logs)
        self.assertIn("may still be working: ask the user", self.opened(log.session))
        self.assertNotIn("may still be working: ask", self.opened())

    def test_who_opened_a_chat_is_read_from_the_openers_own_log(self) -> None:
        self.assertNotIn("opened it", self.listed())
        log = self.log("99999999-0000-4000-8000-000000000001")
        log.user("Pick up the export the other chat was doing.")
        log.tool("mcp__knowitall2__pickup", {"chat": example.SESSION[:13]}, "Its log")
        log.write(self.logs)
        self.codex_log("66666666-0000-4000-8000-000000000015", [
            {"type": "UserMessage", "content": [{"type": "text", "text": "Pick it up."}]},
            {"type": "McpToolCall", "server": "knowitall2", "tool": "pickup", "arguments": {"chat": log.session}}])
        found = self.listed(agent="claude-code")   # the other agent's chats are still looked at for this
        self.assertIn(f"Claude Code chat {log.session} opened it", found)
        self.assertIn("Codex chat 66666666-0000-4000-8000-000000000015 opened it", found)
        self.assertNotIn(f"chat {log.session} opened it", self.listed(own=log.session))
        self.assertIn(f"had itself opened chat {example.SESSION[:13]}", self.opened(log.session))


class TheTool(PickupTest):
    def call(self, **arguments: object) -> str:
        memory = mock.Mock(agent="claude-code")
        home = {"CLAUDE_CODE_SESSION_ID": "asking-chat", "KNOWITALL2_HOME": str(self.base / "home")}
        with mock.patch.dict(os.environ, home):
            return pickup.call(memory, arguments, self.repository)

    def test_it_lists_then_opens(self) -> None:
        self.assertIn(example.SESSION, self.call(words="export"))
        for given in ("7c1d9e20", example.SESSION.upper(), f"Claude Code chat {example.SESSION}",
                      f"{example.SESSION}.jsonl"):
            with self.subTest(given):
                self.assertIn(f"{example.SESSION}.jsonl", self.call(chat=given))

    def test_two_chats_that_begin_alike_are_named_in_full(self) -> None:
        log = self.log("7c1d9e20-9999-4000-8000-000000000001")
        log.user("Something else.")
        log.write(self.logs)
        with self.assertRaisesRegex(MemoryInputError, f"(?s)(?=.*{example.SESSION})(?=.*{log.session})"):
            self.call(chat="7c1d9e20")

    def test_a_home_that_cannot_be_written_or_is_damaged_does_not_lose_the_answer(self) -> None:
        self.codex_log("66666666-0000-4000-8000-000000000016",
                       [{"type": "UserMessage", "content": [{"type": "text", "text": "Sort it."}]}])
        with mock.patch.object(pickup, "write_text_atomic", side_effect=PermissionError("no")):
            self.assertIn("Sort it.", self.call())
        kept = self.base / "home" / "pickup" / "codex-folders.json"
        kept.parent.mkdir(parents=True, exist_ok=True)
        for damaged in ('{"a": 1}', "[]", '{"a": [1, 2]}', ""):
            with self.subTest(damaged):
                kept.write_text(damaged, encoding="utf-8")
                self.assertIn("Sort it.", self.call())

    def test_what_it_cannot_do_is_said_plainly(self) -> None:
        for wrong, said in (({"chat": "nothing1"}, "No chat of"), ({"chat": "99999999-1234"}, "No chat of"),
                            ({"days": 0}, "from 1 to 90"),
                            ({"agent": "gemini"}, "claude-code or codex"), ({"words": 3}, "must be text"),
                            ({"project_path": str(self.base)}, "is not a project")):
            with self.subTest(wrong), self.assertRaisesRegex(MemoryInputError, said):
                self.call(**wrong)

    def test_every_argument_the_tool_offers_is_one_the_call_takes(self) -> None:
        offered = next(tool for tool in TOOLS if tool["name"] == "pickup")["inputSchema"]["properties"]
        self.assertEqual(set(offered), {"words", "agent", "days", "chat", "project_path"})
        self.assertIn("7c1d9e20", self.call(words="export", agent="claude-code", days=3,
                                            project_path=str(self.repository)))


if __name__ == "__main__":
    unittest.main()
