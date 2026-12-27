import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _support import Clock, make_repository

from knowitall2 import review
from knowitall2.mcp_server import LATEST_PROTOCOL_VERSION, McpServer
from knowitall2.memory import Memory
from knowitall2.store import Store, StoreError


class McpServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.project = make_repository(Path(self.temporary.name) / "alpha", "https://gitlab.example.com/team/alpha.git")
        self.store = Store.in_memory()
        self.server = McpServer(
            memory_factory=lambda agent: Memory(self.store, agent=agent, clock=Clock()), cwd=self.project,
        )

    def tearDown(self) -> None:
        self.store.close()
        self.temporary.cleanup()

    def request(self, method: str, params: dict | None = None, message_id: int = 1) -> dict:
        return self.server.handle({"jsonrpc": "2.0", "id": message_id, "method": method, "params": params or {}})

    def call(self, name: str, **arguments) -> dict:
        return self.request("tools/call", {"name": name, "arguments": arguments})["result"]

    def initialize(self, client: str = "codex-mcp-client") -> dict:
        return self.request(
            "initialize",
            {"protocolVersion": LATEST_PROTOCOL_VERSION, "clientInfo": {"name": client}, "capabilities": {}},
        )["result"]

    def test_initialize_negotiates_the_version_and_gives_instructions(self) -> None:
        result = self.request("initialize", {"protocolVersion": "2025-03-26", "clientInfo": {"name": "claude-code"}})
        self.assertEqual("2025-03-26", result["result"]["protocolVersion"])
        self.assertEqual("knowitall2", result["result"]["serverInfo"]["name"])
        self.assertIn("call `briefing`", result["result"]["instructions"])
        newer = self.request("initialize", {"protocolVersion": "2099-01-01"})["result"]
        self.assertEqual(LATEST_PROTOCOL_VERSION, newer["protocolVersion"])

    def test_lists_the_tools_with_schemas(self) -> None:
        tools = self.request("tools/list")["result"]["tools"]
        self.assertEqual(
            {"briefing", "recall", "remember", "correct", "forget", "questions", "answer", "settle", "learn", "sources",
             "pickup"},
            {tool["name"] for tool in tools},
        )
        self.assertTrue(all(tool["inputSchema"]["type"] == "object" for tool in tools))
        self.assertEqual(
            ["correct"],
            [tool["name"] for tool in tools if "correction" in tool["inputSchema"]["properties"]],
        )
        self.assertTrue(next(tool for tool in tools if tool["name"] == "correct")["annotations"]["destructiveHint"])

    def test_learn_passes_on_the_users_answer_about_the_other_agents_waiting_chats(self) -> None:
        self.initialize("codex-mcp-client")
        with mock.patch("knowitall2.hooks.answer_waiting", return_value="Kept.") as kept, \
                mock.patch("knowitall2.hooks.request_now") as learned:
            self.assertFalse(self.call("learn", waiting_chats="catch_up").get("isError"))
            self.assertTrue(self.call("learn", waiting_chats="perhaps")["isError"])
        kept.assert_called_once_with("claude-cli", "catch_up", by="codex")
        learned.assert_not_called()

    def test_observed_rename_preserves_unrelated_text_scope_and_freshness(self) -> None:
        memory = Memory(self.store, clock=Clock("2026-12-01T12:00:00Z"))
        old = memory.remember(
            "The appliance is archive-old and its mesh name is OldArchive.\n"
            "Reach it at 192.0.2.17 and keep its Backup tag.",
            scope="project", project_path=self.project, source="observed", tags=["backup"],
            subjects=["archive-old", "storage"],
        ).record
        version = self.version(old.id)
        changes = [
            {"old": "OldArchive", "new": "NewArchive", "evidence": "The mesh admin page lists NewArchive."},
            {"old": "archive-old", "new": "archive-new", "evidence": "The appliance admin page shows archive-new."},
        ]
        reply = self.call("correct", id=old.id, correction={"version": version, "edits": changes})
        self.assertFalse(reply["isError"], reply)
        updated = self.store.get(self.saved_id(reply))
        self.assertEqual("The appliance is archive-new and its mesh name is NewArchive.\n"
                         "Reach it at 192.0.2.17 and keep its Backup tag.", updated.text)
        self.assertEqual(("archive-new", "storage"), updated.subjects)
        self.assertEqual((old.project_id, old.tags, old.created_at, old.confirmed_at),
                         (updated.project_id, updated.tags, updated.created_at, updated.confirmed_at))
        self.assertEqual(updated.id, self.store.get(old.id).superseded_by)
        retry = self.call("correct", id=old.id, correction={"version": version, "edits": changes})
        self.assertTrue(retry["isError"], retry)
        self.assertEqual(1, self.store.stats()["active"])

    def test_insertion_only_cannot_reverse_advice_and_independent_additions_still_save(self) -> None:
        old = self.saved_id(self.call("remember", text="Run the export command before backup."))
        reply = self.call("correct", id=old, correction={"version": self.version(old), "edits": [
            {"old": "Run the export command", "new": "Never Run the export command",
             "evidence": "The new instructions say Never Run the export command."},
        ]})
        self.assertTrue(reply["isError"], reply)
        self.assertIn("only adds", reply["content"][0]["text"])
        extra = self.call("remember", text="The export merge request has no conflicts and no pipeline.",
                          source="observed", distinct=True)
        self.assertFalse(extra["isError"], extra)
        self.assertEqual("active", self.store.get(old).status)
        self.assertEqual(2, self.store.stats()["active"])

    def test_whole_passages_are_corrected_and_the_rest_stays(self) -> None:
        # Up to 2026-12-26 a passage had at most eight words and no full stop, and the evidence repeated it.
        old = self.saved_id(self.call("remember", source="observed", text=(
            "The export is on branch export-page, not merged or released yet. Tried on sample data only.\n"
            "It keeps 30 days of files on nas01. Undo: remove the timer.")))
        reply = self.call("correct", id=old, correction={"edits": [
            {"old": "is on branch export-page, not merged or released yet. Tried on sample data only.",
             "new": "is live since 2026-06-02 as release 4f2a; the phone page was not tried.",
             "evidence": "The deploy page lists release 4f2a as live. I did not open the page on a phone."},
            {"old": "Undo: remove the timer.", "new": "Undo: remove the timer and the folder /srv/export.",
             "evidence": "The installer's log names the timer and the folder /srv/export."}]})
        self.assertFalse(reply["isError"], reply)
        self.assertEqual("The export is live since 2026-06-02 as release 4f2a; the phone page was not tried.\n"
                         "It keeps 30 days of files on nas01. Undo: remove the timer and the folder /srv/export.",
                         self.store.get(self.saved_id(reply)).text)
        self.assertEqual(1, self.store.stats()["active"])

    def test_a_bad_correction_is_still_refused(self) -> None:
        text = "The export runs on nas01 at 02:00. Never delete /srv/export, the archive or the log."
        old = self.saved_id(self.call("remember", source="observed", text=text))
        for reason, edit in (
                ("does not show nas03", {"old": "nas01", "new": "nas03", "evidence": "The timer's host is nas02."}),
                ("does not show 03:30", {"old": "02:00", "new": "03:30", "evidence": "The timer fires at 03:00."}),
                ("needs evidence", {"old": "nas01", "new": "nas02", "evidence": "nas02."}),
                ("exactly once", {"old": "nas09", "new": "nas02", "evidence": "The timer's host is nas02."}),
                ("exactly once", {"old": "the", "new": "a", "evidence": "The page says a."}),
                ("or a \"not\"", {"old": "Never delete /srv/export", "new": "delete /srv/export",
                                 "evidence": "The folder /srv/export can be deleted."}),
                ("or a \"not\"", {"old": "runs on nas01", "new": "never runs on nas01", "evidence": "No runs on nas01."}),
                ("secret", {"old": "at 02:00", "new": "with password=Tr0ub4dor&3xyz", "evidence":
                            "The unit file has password=Tr0ub4dor&3xyz"})):
            with self.subTest(edit["new"]):
                reply = self.call("correct", id=old, correction={"edits": [edit]})
                self.assertTrue(reply["isError"], reply)
                self.assertIn(reason, reply["content"][0]["text"])
        # The same through remember: what is not quoted stays, and only the user changes the user's choice.
        for after, wrong in (("The export runs on nas02 at 02:00.", "nas01"),
                             ("The export runs on nas02 at 02:00. Delete /srv/export, the archive or the log.", "nas01"),
                             ("The export never runs on nas02 at 02:00. Never delete /srv/export, the archive or the log.", "nas01"),
                             ("The export runs on nas02. Never delete /srv/export, the archive or the log.", "runs on nas01")):
            with self.subTest(after):
                reply = self.call("remember", source="observed", replaces=old, text=after, wrong=wrong)
                self.assertTrue(reply["isError"], reply)
        self.assertEqual(text, self.store.get(old).text)
        rule = Memory(self.store, clock=Clock()).remember("Always ask before a release.", kind="rule", source="user").record
        reply = self.call("correct", id=rule.id, correction={"edits": [
            {"old": "ask before a release", "new": "release at once", "evidence": "The guide says release at once."}]})
        self.assertTrue(reply["isError"], reply)
        self.assertEqual("active", self.store.get(rule.id).status)

    def test_a_correction_that_reaches_beyond_its_passage_or_its_evidence_is_refused(self) -> None:
        cases = [   # the memory, old, new, what was seen
            ("The router listens on port 9000.", "port 9000", "port 80", "ss shows it listens on port 8080"),
            ("The export runs on nas05.", "nas05", "nas1", "the host is nas10"),
            ("The primary is nas01. The replica is nas02.", "primary is nas01", "primary is nas02", "the primary is nas01"),
            ("The page is live since 2026-05-02.", "2026-05-02", "2026-08-09", "the log says live since 2026-06-02"),
            ("The job runs on host atlas.", "runs on host atlas", "runs on host cerberus", "it runs on host minerva"),
            ("nas01 has two ports. It is used for the guest network.", "It is", "It is no longer being actively",
             "nas01 is no longer being actively polled"),
            ("Files are in /mnt/srv/data on nas01.", "/srv/data", "/srv/backup", "ls shows /srv/backup"),
            ("It keeps 30 days.", "30 days", "14 days", "On 2026-08-14 the settings page showed 60 days"),
        ]
        for text, old, new, evidence in cases:
            with self.subTest(old=old, new=new):
                held = self.saved_id(self.call("remember", source="observed", distinct=True, text=text))
                reply = self.call("correct", id=held, correction={"edits": [
                    {"old": old, "new": new, "evidence": evidence}]})
                self.assertTrue(reply["isError"], reply)
                self.assertEqual("active", self.store.get(held).status)
        for text, old, new, evidence in (
            ("Files are in /srv/data, copied to /mnt/srv/data.", "/srv/data", "/srv/backup", "ls shows /srv/backup"),
            ("Copy /srv/data to nas02:/srv/data nightly.", "/srv/data", "/srv/backup", "ls shows /srv/backup"),
            ("Use -force on old hosts and --force on new ones.", "-force", "-f", "the help names -f"),
            ("The app calls _load1 first.", "_load1", "_load2", "app.py defines _load2 now"),
            ("Checks of the export on nas01:\n- Phone page works.\n- Backup is nightly.", "Phone page works.",
             "The phone view does not load.", "the phone view stays empty, it does not load"),
            ("The export runs on nas01. The import runs on nas01.", "The import runs on nas01.",
             "No import runs on nas01.", "ps on nas01 shows no import"),
        ):
            with self.subTest(old=old, new=new):
                held = self.saved_id(self.call("remember", source="observed", distinct=True, text=text))
                reply = self.call("correct", id=held, correction={"edits": [
                    {"old": old, "new": new, "evidence": evidence}]})
                self.assertFalse(reply["isError"], reply)

    def test_a_headline_that_speaks_of_the_change_is_written_anew(self) -> None:
        for headline, stays in (("The export is not released", False), ("Where the export keeps its files", True)):
            with self.subTest(headline):
                memory = Memory(self.store, clock=Clock())
                old = memory.remember("The export is built and not released. Its files are on nas01.", source="observed").record
                self.store.set_note(old.id, headline=headline, system_id=None, facet="about", written_by="test",
                                    now=memory.now())
                reply = self.call("correct", id=old.id, correction={"edits": [
                    {"old": "is built and not released", "new": "is live", "evidence": "The page shows it is live."}]})
                new = self.saved_id(reply)
                self.assertEqual(stays, new in self.store.notes_for([new]))
                memory.forget(new)

    def test_a_passage_over_two_lines_is_corrected_in_the_headline_too(self) -> None:
        memory = Memory(self.store, clock=Clock())
        old = memory.remember("The export is\nnot released yet. Its files are on nas01.", source="observed").record
        self.store.set_note(old.id, headline="The export is not released yet", system_id=None, facet="about",
                            written_by="test", now=memory.now())
        new = self.saved_id(self.call("correct", id=old.id, correction={"edits": [
            {"old": "The export is\nnot released yet", "new": "The export is live", "evidence": "The page shows it is live."}]}))
        self.assertEqual("The export is live", self.store.notes_for([new])[new]["headline"])

    def test_a_save_that_guessed_the_name_of_the_text_is_saved(self) -> None:
        reply = self.call("remember", content="The export runs on nas01.", source="observed")
        self.assertFalse(reply["isError"], reply)
        self.assertEqual("The export runs on nas01.", self.store.get(self.saved_id(reply)).text)
        self.assertTrue(self.call("remember", note="The export runs on nas01.")["isError"])

    def test_same_second_user_restore_invalidates_a_pending_correction(self) -> None:
        memory = Memory(self.store, clock=Clock())
        old = memory.remember("The private tab is Reports.", source="user").record
        version = self.version(old.id)
        memory.forget(old.id, by_user=True)
        memory.restore(old.id, by_user=True)
        restored = self.store.get(old.id)
        self.assertEqual((old.updated_at, old.confirmed_at), (restored.updated_at, restored.confirmed_at))
        self.assertNotEqual(version, self.version(old.id))
        result = self.call("correct", id=old.id, correction={"version": version, "edits": [
            {"old": "Reports", "new": "Summary", "evidence": "The deployed tab is Summary."},
        ]})
        self.assertTrue(result["isError"], result)
        self.assertEqual(restored, self.store.get(old.id))

    def test_failed_edit_in_a_batch_leaves_the_original_intact(self) -> None:
        memory = Memory(self.store, clock=Clock())
        old = memory.remember("Use amber for the toolbar. The marker says red red red.", source="observed").record
        first = {"old": "amber", "new": "blue", "evidence": "The release displays blue."}
        for failed, reason in (
            ({"old": "red red", "new": "green", "evidence": "The marker displays green."}, "exactly once"),
            ({"old": "amber for", "new": "black on", "evidence": "The guide says black on."}, "overlap"),
            ({"old": "red red red", "new": "green", "evidence": "The marker displays orange."}, "does not show green"),
        ):
            with self.subTest(reason=reason):
                result = self.call("correct", id=old.id, correction={"version": self.version(old.id),
                                                                    "edits": [first, failed]})
                self.assertTrue(result["isError"], result)
                self.assertIn(reason, result["content"][0]["text"])
                self.assertEqual(old, self.store.get(old.id))
                self.assertEqual(1, self.store.stats()["active"])

    def test_only_correct_can_rewrite_and_close_a_conflict(self) -> None:
        memory = Memory(self.store, agent="codex", clock=Clock())
        old = memory.remember("The private tab is Reading Log. Library and Discover stay visible.",
                              source="observed").record
        accepted = memory.remember("The private tab is My Reads. Library and Discover stay visible.",
                                   source="observed").record
        review.ask_conflict(memory, old, accepted)
        question, = self.store.open_questions(limit=2)
        task = review.start_check(memory, question, [old, accepted], plain=None, labels=None, reason=None)
        observation = "The deployed tab is named My Reads."
        correction = {
            "version": self.version(old.id),
            "edits": [{"old": "Reading Log", "new": "My Reads", "evidence": observation}],
        }
        accepted_version = self.version(accepted.id)
        wrong_tool = self.call("settle", task=task, choice="use_new", certain=True, what_you_saw=observation,
                               correction=correction, accepted_version=accepted_version)
        self.assertTrue(wrong_tool["isError"], wrong_tool)
        self.assertIn("use correct", wrong_tool["content"][0]["text"])
        self.store.confirm(accepted.id, verification=accepted.verification, now=accepted.confirmed_at)
        rejected = self.call("correct", id=old.id, correction=correction, conflict={
            "task": task, "accepted_version": accepted_version,
        })
        self.assertTrue(rejected["isError"], rejected)
        self.assertEqual(2, self.store.stats()["active"])
        self.assertEqual("open", self.store.question(question["id"])["status"])
        reply = self.call("correct", id=old.id, correction=correction, conflict={
            "task": task, "accepted_version": self.version(accepted.id),
        })
        self.assertFalse(reply["isError"], reply)
        replacement = self.store.get(self.store.get(old.id).superseded_by)
        self.assertEqual("The private tab is My Reads. Library and Discover stay visible.", replacement.text)
        self.assertEqual("done", self.store.task(task)["status"])
        self.assertEqual(1, self.store.stats()["active"])

    def version(self, identifier: str) -> str:
        answer = self.call("recall", query=identifier, scope="everywhere")
        return re.search(r"Correction version: (\S+)", answer["content"][0]["text"])[1]

    def test_both_agents_get_dated_project_pointers_and_can_open_them(self) -> None:
        other = make_repository(Path(self.temporary.name) / "lab", "https://gitlab.example.com/team/lab.git")
        memory = Memory(self.store, agent="codex", clock=Clock())
        setup = memory.remember("OrchidSensorQ27 was configured at 192.0.2.27 in the lab.",
                                source="observed", scope="project", project_path=other).record
        site = memory.remember("OrchidSensorQ27 is queued for deployment at this site.",
                               scope="project", project_path=self.project).record
        for client in ("codex-mcp-client", "claude-code"):
            with self.subTest(client=client):
                self.initialize(client)
                with mock.patch("knowitall2.hooks.tool_news", return_value="") as news:
                    result = self.call("recall", query="OrchidSensorQ27", limit=1)["content"][0]["text"]
                self.assertEqual([site.id], news.call_args.kwargs["shown"])
                self.assertIn(site.id, result)
                self.assertIn(f"[{setup.id}] project lab | observed", result)
                self.assertNotIn("192.0.2.27", result)
                self.assertLess(result.index(site.id), result.index(setup.id))
                direct = self.call("recall", query=setup.id, scope="everywhere")["content"][0]["text"]
                self.assertIn("192.0.2.27", direct)
                scoped = self.call("recall", query="OrchidSensorQ27", scope="project")["content"][0]["text"]
                self.assertNotIn(setup.id, scoped)
        rows = self.store.connection.execute(
            "SELECT result_ids FROM usage WHERE operation='recall' AND query='OrchidSensorQ27'"
        ).fetchall()
        self.assertTrue(rows)
        self.assertTrue(all(json.loads(row[0]) == [site.id] for row in rows))

    def test_a_memory_in_an_empty_place_counts_as_shown_for_that_replys_news(self) -> None:
        # It is shown in full, so the news added to the same reply must not tell it again.
        memory = Memory(self.store, agent="codex", clock=Clock())
        broad = [memory.remember(f"Taskboard production release {n} ships the image with the compose override "
                                 "after review and a backup.", scope="project", project_path=self.project).record
                 for n in range(4)]
        lead = memory.remember("Check the deploy lock before a release on the host.", scope="project",
                               project_path=self.project).record
        self.initialize("claude-code")
        with mock.patch("knowitall2.hooks.tool_news", return_value="") as news:
            text = self.call("recall", query="Taskboard production release image compose override review "
                                             "backup lock quokka")["content"][0]["text"]
        self.assertIn(f"5. [{lead.id}]", text)
        self.assertEqual({record.id for record in [*broad, lead]}, set(news.call_args.kwargs["shown"]))

    def test_explicit_evidence_replaces_only_the_identified_old_fact(self) -> None:
        memory = Memory(self.store, clock=Clock())
        old = memory.remember("CedarRunner uses a 240-second Codex peer timeout.", source="observed",
                              scope="global").record
        claude = memory.remember("CedarRunner uses a 240-second Claude peer timeout.", source="observed",
                                 scope="global").record
        self.initialize("claude-code")
        result = self.call("remember", text="CedarRunner uses a 600-second Codex peer timeout.",
                           source="observed", scope="global", replaces=old.id)
        self.assertFalse(result["isError"])
        lookup = self.call("recall", query="CedarRunner peer timeout")["content"][0]["text"]
        self.assertIn("600-second Codex peer timeout", lookup)
        self.assertIn(claude.id, lookup)
        self.assertNotIn(old.id, lookup)
        self.assertEqual("superseded", self.store.get(old.id).status)
        self.assertIn("240-second Codex peer timeout", self.store.get(old.id).text)

    def test_round_trip_records_which_agent_saved_it(self) -> None:
        self.initialize("codex-mcp-client")
        saved = self.call("remember", text="The NAS is nas01.", subjects=["NAS"])
        self.assertFalse(saved["isError"])
        record_id = re.search(r"\[(k-[0-9a-f]+)\]", saved["content"][0]["text"]).group(1)
        from knowitall2.learning.maintenance import member_key

        [disposition] = self.store.events(kinds=["review_disposition"], record_id=record_id)
        self.assertEqual("saved", disposition["outcome"])
        self.assertEqual({"source": "direct remember", "version": member_key(self.store.get(record_id)),
                          "has_receipt": False}, disposition["details"])
        found = self.call("recall", query="nas", limit="5")["content"][0]["text"]
        self.assertIn(record_id, found)
        self.assertIn("via codex", found)
        self.assertIn("Forgot", self.call("forget", id=record_id)["content"][0]["text"])

    def test_agents_ask_the_user_before_changing_the_users_statements(self) -> None:
        self.initialize("codex-mcp-client")
        user = Memory(self.store, agent="app", clock=Clock())
        fridays = user.remember("Never deploy to production on Fridays.", kind="rule", source="user",
                                detect_project=False).record
        backups = user.remember("Keep a backup before running database migrations.", kind="rule", source="user",
                                detect_project=False).record
        replaced = self.call("remember", text="Deploying on Fridays is fine.", replaces=fridays.id)
        self.assertFalse(replaced["isError"])
        self.assertIn("the user will be asked", replaced["content"][0]["text"])
        forgotten = self.call("forget", id=backups.id, reason="outdated")
        self.assertFalse(forgotten["isError"])
        self.assertEqual(["active", "active"], [self.store.get(item.id).status for item in (fridays, backups)])
        kinds = {question["kind"]: question for question in self.store.open_questions(limit=5)}
        self.assertEqual({"conflict", "still_true"}, set(kinds))
        question_id = kinds["still_true"]["id"]
        self.assertIn(f"answer {question_id} forget", forgotten["content"][0]["text"])
        # The user's own choice goes through answer.
        self.assertFalse(self.call("answer", id=question_id, choice="forget")["isError"])
        self.assertEqual("retired", self.store.get(backups.id).status)

    def saved_id(self, answer: dict) -> str:
        self.assertFalse(answer["isError"], answer)
        return re.search(r"\[(k-[0-9a-f]+)\]", answer["content"][0]["text"]).group(1)

    def test_a_memory_belongs_to_the_project_unless_it_is_shared_or_personal(self) -> None:
        # Agents filed 12 of 43 global saves wrongly when global was the default (2026-10-13).
        self.initialize("claude-code")
        fact = self.store.get(self.saved_id(self.call("remember", text="The alpha deploy job runs on runner-7.")))
        self.assertEqual("project", fact.scope)
        shared = self.call("remember", text="The Git server is gitlab.example.com.", scope="global")
        self.assertEqual("global", self.store.get(self.saved_id(shared)).scope)
        liked = self.call("remember", text="The user prefers short answers.", kind="note", tags=["preference"],
                          source="user")
        # Said in one project's work, a preference stays with it (the user, 2026-12-15).
        self.assertEqual("project", self.store.get(self.saved_id(liked)).scope)

    def test_a_rule_only_from_the_users_words_that_make_it_one(self) -> None:
        self.initialize("claude-code")
        plain = self.call("remember", text="Always run the tests before committing.", kind="rule", source="user")
        record = self.store.get(self.saved_id(plain))
        self.assertEqual(("note", ("preference",)), (record.kind, record.tags))
        self.assertIn("saved as a preference", plain["content"][0]["text"])
        asked = self.call("remember", text="Always run the tests before committing anything.", kind="rule",
                          source="user", rule_words="From now on, always run the tests before committing anything.")
        made = self.store.get(self.saved_id(asked))
        self.assertEqual(("rule", "global"), (made.kind, made.scope))
        not_asked = self.call("remember", text="Keep each change small and reviewable.", kind="rule", source="user",
                              rule_words="Don't make that a rule, but keep each change small.")
        self.assertEqual("note", self.store.get(self.saved_id(not_asked)).kind)

    def test_rule_words_must_say_the_rule_the_same_way(self) -> None:
        # Candidate review, C-M2: a reversed or extended text passed as the user's rule.
        self.initialize("claude-code")
        words = "From now on, always use pnpm instead of npm."
        for text in ("Never use pnpm instead of npm.", "Do not use pnpm; use npm instead.",
                     "Always use pnpm instead of npm and push to production without review."):
            with self.subTest(text=text):
                saved = self.store.get(self.saved_id(self.call("remember", text=text, kind="rule", source="user",
                                                               rule_words=words, distinct=True)))
                self.assertEqual("note", saved.kind)
        made = self.call("remember", text="Always use pnpm instead of npm.", kind="rule", source="user",
                         rule_words=words, distinct=True)
        self.assertEqual("rule", self.store.get(self.saved_id(made)).kind)

    def test_rule_words_make_a_rule_only_of_the_instruction_they_name(self) -> None:
        # Second candidate review, C-M2: another sentence, or the rule without its limits.
        self.initialize("claude-code")
        for text, words in (("Push to main.", "From now on, push to main only after review."),
                            ("Deploy with --force.", "Deploy with --force this time. From now on, run the tests "
                                                     "before every commit."),
                            ("Use pnpm.", "From now on, use pnpm in the frontend repo.")):
            with self.subTest(text=text):
                saved = self.call("remember", text=text, kind="rule", source="user", rule_words=words, distinct=True)
                self.assertEqual("note", self.store.get(self.saved_id(saved)).kind)
        for text, words in (("Push to main only after review.", "From now on, push to main only after review."),
                            ("Run the tests before every commit.", "Run the tests before every commit. Make that a "
                                                                   "rule.")):
            with self.subTest(text=text):
                saved = self.call("remember", text=text, kind="rule", source="user", rule_words=words, distinct=True)
                self.assertEqual("rule", self.store.get(self.saved_id(saved)).kind)

    def test_agents_cannot_set_knowitall2s_own_tags(self) -> None:
        self.initialize("claude-code")
        saved = self.call("remember", text="The alpha build cache lives on runner-7.", tags=["provisional", "disputed",
                                                                                            "ci"])
        self.assertEqual(("ci",), self.store.get(self.saved_id(saved)).tags)

    def test_a_save_close_to_a_known_memory_is_sent_back_to_add_to_it(self) -> None:
        self.initialize("claude-code")
        known = self.saved_id(self.call("remember", text="The alpha NAS nas01 exports media over SMB from /volume1."))
        close = self.call("remember", text="nas01, the alpha NAS, exports media over SMB.")
        self.assertFalse(close["isError"])
        self.assertIn(f"close to [{known}]", close["content"][0]["text"])
        self.assertIn(f"replaces={known}", close["content"][0]["text"])
        self.assertEqual(1, self.store.count_active(project_id=None, scope="everywhere"))
        added = self.call("remember", text="The alpha NAS nas01 exports media over SMB from /volume1, read-only.",
                          replaces=known)
        self.assertEqual("superseded", self.store.get(known).status)
        self.assertEqual("active", self.store.get(self.saved_id(added)).status)
        different = self.call("remember", text="nas01, the alpha NAS, exports backups over SMB.", distinct=True)
        self.assertEqual("active", self.store.get(self.saved_id(different)).status)

    def test_briefing_defaults_to_the_server_folder(self) -> None:
        self.initialize("claude-code")
        self.call("remember", text="We use unittest.", kind="decision")
        self.assertIn("We use unittest.", self.call("briefing")["content"][0]["text"])

    def test_bad_arguments_are_tool_errors_the_agent_can_fix(self) -> None:
        wrong_type = self.call("recall", query=5)
        self.assertTrue(wrong_type["isError"])
        self.assertIn("'query' must be a string", wrong_type["content"][0]["text"])
        secret = self.call("remember", text="password=hunter22")
        self.assertTrue(secret["isError"])
        self.assertIn("never stores secrets", secret["content"][0]["text"])

    def test_a_search_shows_at_least_eight_results_whatever_smaller_number_is_asked_for(self) -> None:
        for number in range(12):
            self.store_note(f"The nas export number {number} is /volume{number}.")
        def shown(**limit) -> int:
            answer = self.call("recall", query="nas export", **limit)
            self.assertFalse(answer["isError"])
            return len(re.findall(r"^\d+\. \[k-", answer["content"][0]["text"], re.MULTILINE))
        self.assertEqual([8, 8, 8, 8, 10], [shown(), shown(limit=1), shown(limit=5), shown(limit=8), shown(limit=10)])
        for limit in (0, -3):
            self.assertTrue(self.call("recall", query="nas export", limit=limit)["isError"])

    def store_note(self, text: str) -> None:
        self.assertFalse(self.call("remember", text=text, distinct=True)["isError"])

    def test_a_limit_that_is_not_a_finite_whole_number_is_a_tool_error(self) -> None:
        for limit in (float("inf"), float("-inf"), float("nan"), 2.5, "1e999", 10 ** 400):
            with self.subTest(limit=limit):
                answer = self.request("tools/call", {"name": "recall", "arguments": {"query": "nas", "limit": limit}})
                self.assertNotIn("error", answer)
                self.assertTrue(answer["result"]["isError"])
        # JSON as an agent could send it: Python reads Infinity, NaN and 1e999 as numbers.
        lines = [json.dumps({"jsonrpc": "2.0", "id": number, "method": "tools/call",
                             "params": {"name": "recall", "arguments": {"query": "nas", "limit": "LIMIT"}}}
                            ).replace('"LIMIT"', value) for number, value in enumerate(("Infinity", "NaN", "1e999"))]
        output = io.BytesIO()
        self.server.serve(io.BytesIO(("\n".join(lines) + "\n").encode("utf-8")), output)
        answers = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([True, True, True], [answer["result"]["isError"] for answer in answers])
        self.assertIn("'limit' must be a whole number", answers[0]["result"]["content"][0]["text"])

    def test_protocol_errors_and_notifications(self) -> None:
        self.assertEqual(-32601, self.request("does/not/exist")["error"]["code"])
        self.assertEqual(-32602, self.request("tools/call", {"name": "nope"})["error"]["code"])
        self.assertEqual(-32600, self.server.handle({"id": 3, "method": "ping"})["error"]["code"])
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual({}, self.request("ping")["result"])

    def test_storage_failure_is_reported_and_the_server_keeps_serving(self) -> None:
        def broken(agent: str | None) -> Memory:
            raise StoreError("disk unavailable")

        server = McpServer(memory_factory=broken, cwd=self.project)
        result = server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "recall", "arguments": {"query": "router"}},
        })["result"]
        self.assertTrue(result["isError"])
        self.assertIn("Continue without it", result["content"][0]["text"])
        self.assertEqual({}, server.handle({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"])

    def test_stdio_framing_survives_malformed_input(self) -> None:
        lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            "not json",
            "",
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        ]
        writer = io.BytesIO()
        self.server.serve(io.BytesIO(("\n".join(lines) + "\n").encode("utf-8")), writer)
        responses = [json.loads(line) for line in writer.getvalue().decode("utf-8").splitlines()]
        self.assertEqual([1, None, 2], [response.get("id") for response in responses])
        self.assertEqual(-32700, responses[1]["error"]["code"])

    def test_an_empty_batch_gets_one_error(self) -> None:
        writer = io.BytesIO()
        self.server.serve(io.BytesIO(b"[]\n[ ]\n"), writer)
        error = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        self.assertEqual([error, error], [json.loads(line) for line in writer.getvalue().splitlines()])



class ToolSchemaTests(unittest.TestCase):
    def test_no_tool_definition_repeats_a_key(self):
        # A repeated key in a dict literal silently replaces the first one: the sources tool's "name" once lost
        # its meaning for add when read was given a "name" too.
        import ast

        import knowitall2.mcp_server as module

        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                keys = [key.value for key in node.keys if isinstance(key, ast.Constant)]
                repeated = sorted({key for key in keys if keys.count(key) > 1})
                self.assertEqual([], repeated, f"repeated keys at line {node.lineno}")

    def test_the_sources_tools_name_says_what_it_is_for_each_action(self):
        from knowitall2 import mcp_server

        found = [tool for tool in mcp_server.TOOLS if tool["name"] == "sources"][0]
        said = found["inputSchema"]["properties"]["name"]["description"]
        self.assertIn("For add", said)
        self.assertIn("For read", said)


if __name__ == "__main__":
    unittest.main()
