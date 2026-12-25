import io
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Iterator
from unittest import mock

from _support import SOURCE_ROOT, Clock, make_repository

from knowitall2 import review, sync
from knowitall2.cli import main
from knowitall2.corrections import Correction, Edit, correction_version
from knowitall2.mcp_server import McpServer
from knowitall2.memory import Memory, MemoryInputError, keywords
from knowitall2.store import APPLYING_KEY, Store, StoreError


class ReviewTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.project = make_repository(Path(self.temporary.name) / "alpha", "https://gitlab.example.com/team/alpha.git")
        self.store = Store.in_memory()
        self.clock = Clock("2026-09-27T12:00:00Z")
        self.memory = Memory(self.store, agent="learner", clock=self.clock)

    def tearDown(self) -> None:
        self.store.close()
        self.temporary.cleanup()

    def save(self, text: str, **options):
        return self.memory.remember(text, project_path=self.project, **options).record

    def conflict(self):
        stated = self.save("The build server is build01.", source="user")
        newer = self.save("The build server is build02.", source="observed")
        self.assertTrue(review.ask_conflict(self.memory, stated, newer))
        [question] = self.store.open_questions(limit=5)
        return stated, newer, question["id"]

    def proposed_rule(self):
        note = self.save(review.UNCONFIRMED_RULE_PREFIX + "Always tag releases.", kind="note")
        self.assertTrue(review.ask_rule(self.memory, note))
        [question] = self.store.open_questions(limit=5)
        return note, question["id"]


class EvidenceTests(ReviewTestCase):
    """Disagreements settled by evidence (2026-10-13: 20 checks were handed to agents and none was done)."""

    def disagree(self, older_source: str = "observed", newer_source: str = "inferred"):
        older = self.save("The CI runner is ci01.", source=older_source)
        newer = self.save("The CI runner is ci02.", source=newer_source)
        self.assertTrue(review.ask_conflict(self.memory, older, newer))
        [question] = self.store.open_questions(limit=5)
        task = review.start_check(self.memory, question, [older, newer], plain=None, labels=None, reason=None)
        return older, newer, question, task

    def test_the_side_the_evidence_does_not_favour_is_marked_and_ranked_lower_while_it_is_checked(self) -> None:
        older, newer, _question, _task = self.disagree()
        self.assertEqual((False, True), ("disputed" in self.store.get(older.id).tags,
                                         "disputed" in self.store.get(newer.id).tags))
        found = self.memory.recall("CI runner", project_path=self.project)
        self.assertIn("another memory disagrees; not settled yet", found)
        self.assertLess(found.index(older.id), found.index(newer.id))

    def test_a_check_no_agent_took_in_a_week_is_settled_by_the_evidence(self) -> None:
        older, newer, question, task = self.disagree()
        self.clock.value = "2026-10-05T12:00:00Z"
        self.assertEqual(1, review.expire_tasks(self.memory)["settled by evidence"])
        self.assertEqual(("active", "retired"), (self.store.get(older.id).status, self.store.get(newer.id).status))
        self.assertNotIn("disputed", self.store.get(older.id).tags)
        self.assertEqual("answered", self.store.question(question["id"])["status"])
        self.assertEqual(0, self.store.count_open_questions())
        # Verified alike, the newer one stands.
        self.store.connection.execute("DELETE FROM questions")
        first = self.save("The deploy window is Tuesday.", source="observed")
        second = self.save("The deploy window is Thursday.", source="observed")
        review.ask_conflict(self.memory, first, second)
        [again] = self.store.open_questions(limit=5)
        review.start_check(self.memory, again, [first, second], plain=None, labels=None, reason=None)
        self.clock.value = "2026-10-14T12:00:00Z"
        review.expire_tasks(self.memory)
        self.assertEqual((second.id, "active"), (self.store.get(first.id).superseded_by,
                                                 self.store.get(second.id).status))

    def test_settling_for_a_newer_memory_never_drops_the_other_details_of_the_older(self) -> None:
        # The newer memory corrects one detail of a memory that says more.
        older = self.save("The NAS SMB service listens on port 1445 and its recovery page is /status.",
                          source="observed")
        newer = self.save("The NAS SMB service listens on port 445.", source="observed")
        self.assertTrue(review.ask_conflict(self.memory, older, newer))
        [question] = self.store.open_questions(limit=5)
        task = review.start_check(self.memory, question, [older, newer], plain=None, labels=None, reason=None)
        reply = review.settle_task(Memory(self.store, agent="codex", clock=self.clock), task, choice="use_new",
                                   found="smbstatus shows port 445", certain=True)
        self.assertIn(f"[{older.id}] also says what [{newer.id}] leaves out", reply)
        self.assertIn(f"use correct on [{older.id}]", reply)
        self.assertEqual(("active", "active"), (self.store.get(older.id).status, self.store.get(newer.id).status))
        # Nor does a week without an answer settle it for the newer one.
        self.assertNotEqual("settled", review._settled_by_evidence(self.memory, question["id"]))
        self.assertEqual("active", self.store.get(older.id).status)

    def test_a_week_without_an_answer_never_drops_what_only_the_older_memory_says(self) -> None:
        # Worded on its own, the newer observation would replace
        # the older after a week with no one looking, and the encryption fact would be gone.
        older = self.save("The service listens on port 1445 and encrypts backups.", source="observed")
        newer = self.save("The service listens on port 445.", source="observed")
        self.assertTrue(review.ask_conflict(self.memory, older, newer))
        [question] = self.store.open_questions(limit=5)
        review.start_check(self.memory, question, [older, newer], plain=None, labels=None, reason=None)
        self.clock.value = "2026-10-05T12:00:00Z"
        counts = review.expire_tasks(self.memory)
        self.assertNotIn("settled by evidence", counts)
        self.assertEqual(1, counts.get("unresolved"))
        self.assertEqual(("active", "active"), (self.store.get(older.id).status, self.store.get(newer.id).status))

    def test_an_incomplete_correction_of_what_the_user_said_about_a_system_is_the_agents_to_finish(self) -> None:
        # It was handed to the user as "the user's own words", though the agent may
        # correct a system fact the user stated, with the whole statement.
        older = self.save("The NAS SMB service listens on port 1445 and its recovery page is /status.",
                          source="user")
        newer = self.save("The NAS SMB service listens on port 445.", source="observed")
        self.assertTrue(review.ask_conflict(self.memory, older, newer))
        [question] = self.store.open_questions(limit=5)
        task = review.start_check(self.memory, question, [older, newer], plain=None, labels=None, reason=None)
        agent = Memory(self.store, agent="codex", clock=self.clock)
        reply = review.settle_task(agent, task, choice="use_new", found="smbstatus shows port 445", certain=True)
        self.assertIn(f"use correct on [{older.id}]", reply)
        self.assertNotIn("the user decides", reply)
        self.assertEqual("unresolved", self.store.question_stage(question["id"])["stage"])
        whole = agent.remember("The NAS SMB service listens on port 445 and its recovery page is /status.",
                               source="observed", replaces=older.id, project_path=self.project)
        self.assertEqual(older.id, whole.replaced.id)

    def test_keeping_the_older_memory_never_drops_what_only_the_newer_says(self) -> None:
        # "keep mine" retired the newer memory whole, with the claims only it had.
        older = self.save("The NAS SMB service listens on port 1445.", source="observed")
        newer = self.save("The NAS SMB service listens on port 445 and its recovery page is /status.",
                          source="observed")
        self.assertTrue(review.ask_conflict(self.memory, older, newer))
        [question] = self.store.open_questions(limit=5)
        self.assertIn("/status", question["prompt"])   # each side shown whole
        task = review.start_check(self.memory, question, [older, newer], plain=None, labels=None, reason=None)
        agent = Memory(self.store, agent="codex", clock=self.clock)
        reply = review.settle_task(agent, task, choice="keep_mine", found="smbstatus shows port 1445", certain=True)
        self.assertIn(f"[{newer.id}] also says what [{older.id}] leaves out", reply)
        self.assertIn(f"use correct on [{newer.id}]", reply)
        self.assertEqual(("active", "active"), (self.store.get(older.id).status, self.store.get(newer.id).status))
        self.assertEqual("unresolved", self.store.question_stage(question["id"])["stage"])

    def test_keeping_the_older_memory_retires_a_newer_one_that_says_nothing_more(self) -> None:
        older = self.save("The NAS SMB service listens on port 1445 and its recovery page is /status.",
                          source="observed")
        newer = self.save("The NAS SMB service listens on port 445.", source="observed")
        self.assertTrue(review.ask_conflict(self.memory, older, newer))
        [question] = self.store.open_questions(limit=5)
        task = review.start_check(self.memory, question, [older, newer], plain=None, labels=None, reason=None)
        reply = review.settle_task(Memory(self.store, agent="codex", clock=self.clock), task, choice="keep_mine",
                                   found="smbstatus shows port 1445", certain=True)
        self.assertTrue(reply.startswith("Settled:"), reply)
        self.assertEqual(("active", "retired"), (self.store.get(older.id).status, self.store.get(newer.id).status))

    def test_a_week_without_an_answer_never_drops_what_only_the_newer_memory_says(self) -> None:
        older = self.save("The service listens on port 1445.", source="user")
        newer = self.save("The service listens on port 445 and encrypts backups.", source="observed")
        self.assertTrue(review.ask_conflict(self.memory, older, newer))
        [question] = self.store.open_questions(limit=5)
        review.start_check(self.memory, question, [older, newer], plain=None, labels=None, reason=None)
        self.clock.value = "2026-10-05T12:00:00Z"
        counts = review.expire_tasks(self.memory)
        self.assertNotIn("settled by evidence", counts)
        self.assertEqual(1, counts.get("unresolved"))
        self.assertEqual(("active", "active"), (self.store.get(older.id).status, self.store.get(newer.id).status))
        self.assertIn("leaves out details", " ".join(self.store.question_stage(question["id"])["findings"]))

    def test_keeping_the_older_memory_never_retires_what_the_user_said(self) -> None:
        older = self.save("The NAS SMB service listens on port 1445 and its recovery page is /status.",
                          source="observed")
        newer = self.save("The NAS SMB service listens on port 445.", source="user")
        self.assertTrue(review.ask_conflict(self.memory, older, newer))
        [question] = self.store.open_questions(limit=5)
        self.assertIsNone(review.settle(Memory(self.store, agent="codex", clock=self.clock), question, "keep_mine",
                                        by="codex", evidence="smbstatus shows port 1445"))
        self.assertEqual("active", self.store.get(newer.id).status)

    def test_a_dispute_ends_with_its_question_however_it_closes(self) -> None:
        # Candidate review, C-M3: a closed question left its memory "disputed" for good.
        older, newer, question, task = self.disagree()
        self.store.retire(older.id, reason="maintenance: temporary status", now=self.clock())
        self.assertEqual(1, review.close_stale(self.memory))
        self.assertEqual(("answered", "memories had already changed"),
                         (self.store.question(question["id"])["status"], self.store.question(question["id"])["answer"]))
        self.assertEqual("done", self.store.task(task)["status"])
        self.assertNotIn("disputed", self.store.get(newer.id).tags)
        self.assertEqual(0, review.close_stale(self.memory))

    def test_a_check_whose_memory_changed_is_closed_not_handed_to_the_user(self) -> None:
        # 2026-11-15: six of the seven questions waiting for the user had lost a memory to maintenance or a
        # correction before their check ran out, and the expiry handed each to the user anyway.
        older, newer, question, task = self.disagree(older_source="user", newer_source="observed")
        self.clock.value = "2026-10-03T00:00:00Z"
        self.store.retire(newer.id, reason="maintenance: temporary status, kept 7 days", now=self.clock())
        self.assertEqual({"escalated": 0, "given up": 0, "no longer needed": 1},
                         review.expire_tasks(self.memory, now=review._parse("2026-10-10T00:00:00Z")))
        self.assertEqual("memories had already changed", self.store.question(question["id"])["answer"])
        self.assertEqual(("done", []), (self.store.task(task)["status"], review.for_user(self.store)))
        # Read before any upkeep comes: a question whose memory changed is never shown or offered.
        again_older = self.save("The CI runner is ci03.", source="user")
        again_newer = self.save("The CI runner is ci04.", source="observed")
        review.ask_conflict(self.memory, again_older, again_newer)
        [open_question] = self.store.open_questions(limit=5)
        review.escalate(self.memory, open_question["id"], finding="test")
        self.store.retire(again_newer.id, reason="replaced", now=self.clock())
        self.assertEqual([], review.for_user(self.store))
        self.assertEqual([], review.in_progress(self.store))

    def test_two_guesses_no_one_checked_stay_unresolved_and_hold_their_memories(self) -> None:
        # Choosing the newer of two guesses is a coin toss, not a check; nor is a fact
        # about a system the user's to judge.
        older, newer, question, task = self.disagree(older_source="inferred", newer_source="inferred")
        counts = review.expire_tasks(self.memory, now=review._parse("2026-10-10T00:00:00Z"))
        self.assertEqual(1, counts["unresolved"])
        self.assertEqual(("open", "unresolved"), (self.store.question(question["id"])["status"],
                                                   review.stage(self.store, question["id"])))
        self.assertEqual(("active", "active"), (self.store.get(older.id).status, self.store.get(newer.id).status))
        self.assertEqual([], review.for_user(self.store, now=review._parse("2027-01-01T00:00:00Z")))
        self.assertEqual([question["id"]], [item["id"] for item in review.in_progress(self.store)])
        # Upkeep leaves them alone: a merge or a partial correction would carry the disagreement into a copy.
        self.assertEqual({older.id, newer.id}, self.store.open_question_record_ids())
        self.assertEqual(0, review.expire_unanswered(self.memory))
        self.store.supersede(older.id, newer.id, now=self.clock(), reason="maintenance: duplicate")
        self.assertEqual(1, review.close_stale(self.memory))

    def test_observations_an_agent_could_not_tell_apart_stay_unresolved(self) -> None:
        older, newer, question, task = self.disagree(older_source="observed", newer_source="observed")
        reply = review.settle_task(Memory(self.store, agent="codex", clock=self.clock), task, choice="keep_both",
                                   found="Both hosts answer.", certain=False)
        self.assertIn("the check stays open", reply)
        review.expire_tasks(self.memory, now=review._parse("2026-10-10T00:00:00Z"))
        self.assertEqual("unresolved", review.stage(self.store, question["id"]))
        self.assertEqual(("active", "active"), (self.store.get(older.id).status, self.store.get(newer.id).status))

    def test_an_agent_that_could_not_tell_stops_the_evidence_ranking_too(self) -> None:
        # Observed against a guess was still settled by rank after an agent said it
        # could not tell.
        older, newer, question, task = self.disagree(older_source="observed", newer_source="inferred")
        review.settle_task(Memory(self.store, agent="codex", clock=self.clock), task, choice="keep_mine",
                           found="Cannot reach the runner.", certain=False)
        review.expire_tasks(self.memory, now=review._parse("2026-10-10T00:00:00Z"))
        self.assertEqual("unresolved", review.stage(self.store, question["id"]))
        self.assertEqual(("active", "active"), (self.store.get(older.id).status, self.store.get(newer.id).status))

    def test_a_question_about_facts_handed_to_the_user_before_is_taken_back(self) -> None:
        # Before 2026-11-15 a check no agent did went to the user, about a system or not.
        older, newer, question, _task = self.disagree()
        self.store.set_question_stage(question["id"], stage="ask_user", now=self.clock())
        self.assertEqual([], review.for_user(self.store))
        self.assertEqual({"unresolved": 1}, review.reconcile(self.memory))
        self.assertEqual("unresolved", review.stage(self.store, question["id"]))
        said = self.save("The build server is build01.", source="user")
        review.ask_conflict(self.memory, said, self.save("The build server is build02.", source="observed"))
        said_question = next(item["id"] for item in self.store.open_questions(limit=5)
                             if item["record_ids"][0] == said.id)
        review.escalate(self.memory, said_question, finding="test")
        self.assertEqual({}, review.reconcile(self.memory))
        self.assertEqual([said_question], [item["id"] for item in review.for_user(self.store)])

    def test_two_things_the_user_said_go_to_the_user_when_no_one_settles_them(self) -> None:
        older, newer, question, task = self.disagree(older_source="user", newer_source="user")
        counts = review.expire_tasks(self.memory, now=review._parse("2026-10-10T00:00:00Z"))
        self.assertEqual(1, counts["escalated"])
        self.assertEqual([question["id"]], [item["id"] for item in review.for_user(self.store)])

    def test_checks_take_turns_in_briefings(self) -> None:
        # Checks end only by age now, so always offering the oldest would hide every other one for a week.
        first, _newer, _question, first_task = self.disagree()
        other = self.save("The deploy host is deploy01.", source="observed")
        review.ask_conflict(self.memory, other, self.save("The deploy host is deploy02."))
        second = next(item for item in self.store.open_questions(limit=5) if item["record_ids"][0] == other.id)
        second_task = review.start_check(self.memory, second, [], plain=None, labels=None, reason=None)
        project = self.memory.project_for(self.project).id
        shown = [review.offer_tasks(self.store, project_id=project, now=f"2026-{day}T12:00:00Z")[0]["id"]
                 for day in ("09-27", "09-28", "09-29", "09-30")]
        self.assertEqual({first_task, second_task}, set(shown[:2]))
        self.assertEqual(shown[:2], shown[2:])

    def test_questions_about_changed_memories_close_without_learning(self) -> None:
        from knowitall2.learning import command
        older, newer, question, _task = self.disagree()
        self.store.retire(newer.id, reason="replaced", now=self.clock())
        command.reconcile_questions(self.store)
        self.assertEqual("answered", self.store.question(question["id"])["status"])

    def test_a_memory_two_questions_check_stays_disputed_until_both_close(self) -> None:
        # Second candidate review, D-L7.
        older, newer, question, _task = self.disagree()
        third = self.save("The CI runner is ci03.", source="observed")
        review.ask_conflict(self.memory, newer, third)
        other = [item for item in self.store.open_questions(limit=5) if item["id"] != question["id"]][0]
        review.answer(self.memory, other["id"], "keep_both")
        self.assertIn("disputed", self.store.get(newer.id).tags)
        review.answer(self.memory, question["id"], "keep_both")
        self.assertNotIn("disputed", self.store.get(newer.id).tags)

    def test_only_a_check_made_now_dates_the_memory_kept(self) -> None:
        # F3: an agent's or KnowItAll2's judgment without a check observes nothing; a check made now does.
        older, newer, question, _task = self.disagree()
        self.clock.value = "2026-10-05T12:00:00Z"
        self.assertEqual(1, review.expire_tasks(self.memory)["settled by evidence"])
        self.assertEqual(("active", "retired"), (self.store.get(older.id).status, self.store.get(newer.id).status))
        self.assertEqual("2026-09-27T12:00:00Z", self.store.get(older.id).confirmed_at)

        self.clock.value = "2026-09-27T12:00:00Z"
        first = self.save("The mail relay is mx01.", source="observed")
        second = self.save("The mail relay is mx02.", source="inferred")
        third = self.save("The mail relay is mx03.", source="inferred")
        for pair in ((first, second), (first, third)):
            review.ask_conflict(self.memory, *pair)
        asked = {tuple(item["record_ids"]): item for item in self.store.open_questions(limit=5)}
        self.assertIn((first.id, second.id), asked)
        self.clock.value = "2026-10-03T12:00:00Z"
        review.settle(self.memory, asked[(first.id, second.id)], "keep_both", by="claude-code", evidence="")
        self.assertEqual(["2026-09-27T12:00:00Z"] * 2,
                         [self.store.get(item.id).confirmed_at for item in (first, second)])
        review.settle(self.memory, asked[(first.id, third.id)], "keep_mine", by="claude-code",
                      evidence="dig mx shows mx01")
        self.assertEqual(("observed", "2026-10-03T12:00:00Z"),
                         (self.store.get(first.id).verification, self.store.get(first.id).confirmed_at))

        # A check made now dates the newer memory it keeps, already observed or not.
        self.clock.value = "2026-09-27T12:00:00Z"
        seen = self.save("The time server is ntp01.", source="observed")
        newer = self.save("The time server is ntp02.", source="observed")
        self.clock.value = "2026-10-03T12:00:00Z"
        review.ask_conflict(self.memory, seen, newer)
        [asked] = [item for item in self.store.open_questions(limit=5) if newer.id in item["record_ids"]]
        review.settle(self.memory, asked, "use_new", by="claude-code", evidence="chronyc sources shows ntp02")
        self.assertEqual(("observed", "2026-10-03T12:00:00Z"),
                         (self.store.get(newer.id).verification, self.store.get(newer.id).confirmed_at))

    def test_the_users_own_choice_still_goes_to_the_user(self) -> None:
        older = self.save("The user prefers releases on Fridays.", kind="note", source="user")
        newer = self.save("Releases happen on Mondays.", source="observed")
        review.ask_conflict(self.memory, older, newer)
        [question] = self.store.open_questions(limit=5)
        review.start_check(self.memory, question, [older, newer], plain=None, labels=None, reason=None)
        self.assertNotIn("disputed", self.store.get(older.id).tags + self.store.get(newer.id).tags)
        self.clock.value = "2026-10-05T12:00:00Z"
        self.assertEqual(1, review.expire_tasks(self.memory)["escalated"])
        self.assertEqual("ask_user", review.stage(self.store, question["id"]))


class AnswerTests(ReviewTestCase):
    def test_keep_mine_retires_the_newer_memory(self) -> None:
        stated, newer, question_id = self.conflict()
        self.assertIn("retired", review.answer(self.memory, question_id, "keep_mine"))
        self.assertEqual("retired", self.store.get(newer.id).status)
        self.assertEqual("active", self.store.get(stated.id).status)
        self.assertEqual(0, self.store.count_open_questions())

    def test_keep_both_keeps_each_memorys_own_verification(self) -> None:
        # "Both" says they do not conflict, not that each is true now: labels and dates stay (F3).
        stated, newer, question_id = self.conflict()
        self.clock.value = "2026-09-28T09:00:00Z"
        self.assertIn("as they are", review.answer(self.memory, question_id, "keep_both"))
        for record_id, verification in ((stated.id, "user_stated"), (newer.id, "observed")):
            record = self.store.get(record_id)
            self.assertEqual(("active", verification), (record.status, record.verification))
            self.assertEqual("2026-09-27T12:00:00Z", record.confirmed_at)

    def test_not_sure_closes_the_question_and_dates_nothing(self) -> None:
        # F3: the app's "Not sure" (and an agent passing it on) closes a conflict as keep_both, vouching for neither.
        stated, newer, question_id = self.conflict()
        self.clock.value = "2026-09-28T09:00:00Z"
        self.assertIn("as they are", review.answer(self.memory, question_id, "not_sure"))
        self.assertEqual(0, self.store.count_open_questions())
        self.assertEqual(["2026-09-27T12:00:00Z"] * 2,
                         [self.store.get(record.id).confirmed_at for record in (stated, newer)])

    def test_declining_a_proposed_rule(self) -> None:
        note, question_id = self.proposed_rule()
        self.assertIn("as a note", review.answer(self.memory, question_id, "keep_note"))
        self.assertEqual(("active", "note"), (self.store.get(note.id).status, self.store.get(note.id).kind))
        other, other_id = self.proposed_rule_about("Always sign commits.")
        review.answer(self.memory, other_id, "forget")
        self.assertEqual("retired", self.store.get(other.id).status)

    def proposed_rule_about(self, text: str):
        note = self.save(review.UNCONFIRMED_RULE_PREFIX + text, kind="note")
        review.ask_rule(self.memory, note)
        question = [item for item in self.store.open_questions(limit=5) if note.id in item["record_ids"]][0]
        return note, question["id"]

    def test_a_question_whose_memories_changed_does_nothing(self) -> None:
        stated, newer, question_id = self.conflict()
        self.memory.forget(newer.id)
        self.assertIn("no longer applies", review.answer(self.memory, question_id, "use_new"))
        self.assertEqual("active", self.store.get(stated.id).status)
        self.assertEqual(0, self.store.count_open_questions())

    def test_bad_answers_are_input_errors(self) -> None:
        _, _, question_id = self.conflict()
        with self.assertRaisesRegex(MemoryInputError, "no question"):
            review.answer(self.memory, "q-00000000", "use_new")
        with self.assertRaisesRegex(MemoryInputError, "use one of: use_new, keep_mine, keep_both"):
            review.answer(self.memory, question_id, "make_rule")
        review.answer(self.memory, f"[{question_id}]", "keep_both")
        with self.assertRaisesRegex(MemoryInputError, "already answered"):
            review.answer(self.memory, question_id, "keep_both")

    def test_the_same_question_is_not_queued_twice(self) -> None:
        stated, newer, _ = self.conflict()
        self.assertFalse(review.ask_conflict(self.memory, stated, newer))
        self.assertEqual(1, self.store.count_open_questions())

    def test_a_failed_answer_changes_nothing(self) -> None:
        note, question_id = self.proposed_rule()
        with mock.patch.object(self.memory.store, "close_question", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                review.answer(self.memory, question_id, "make_rule")
        self.assertEqual("active", self.store.get(note.id).status)
        self.assertEqual(0, self.store.stats()["by_kind"].get("rule", 0))
        self.assertEqual(1, self.store.count_open_questions())


@contextmanager
def stale_first(store: Store, snapshots: dict[str, object]) -> Iterator[None]:
    """``store.get`` and ``store.question`` give each snapshot once, as a read made before another writer
    committed would, and the database as it is after that."""

    real = {"get": store.get, "question": store.question}
    given: set[str] = set()

    def reader(name: str):
        def read(key: str):
            if key in snapshots and key not in given:
                given.add(key)
                return snapshots[key]
            return real[name](key)
        return read

    with mock.patch.object(store, "get", side_effect=reader("get")), \
            mock.patch.object(store, "question", side_effect=reader("question")):
        yield


class RaceTests(ReviewTestCase):
    """Two answers, or an answer and an agent's report, that read the same question before either wrote."""

    def test_a_second_answer_from_a_stale_read_changes_nothing(self) -> None:
        stated, newer, question_id = self.conflict()
        snapshots = {question_id: self.store.question(question_id), stated.id: stated, newer.id: newer}
        review.answer(self.memory, question_id, "keep_mine")
        with stale_first(self.store, snapshots), self.assertRaisesRegex(MemoryInputError, "already answered"):
            review.answer(self.memory, question_id, "use_new")
        self.assertEqual(("active", "user_stated"), (self.store.get(stated.id).status,
                                                     self.store.get(stated.id).verification))
        self.assertEqual("retired", self.store.get(newer.id).status)
        self.assertEqual("keep_mine", self.store.question(question_id)["answer"])
        self.assertFalse(self.store.close_question(question_id, answer="use_new", now=self.clock()))

    def test_an_agents_stale_report_never_changes_what_the_user_just_confirmed(self) -> None:
        # What the user wants: an agent's report never replaces it (what the user said about a system, an agent's
        # observation may).
        older = self.save("Deploy the wiki only on weekends.", kind="note")
        newer = self.save("Deploy the wiki on any day.", kind="note")
        review.ask_conflict(self.memory, older, newer)
        [question] = self.store.open_questions(limit=5)
        task_id = review.start_check(self.memory, question, [older, newer], plain=None, labels=None, reason=None)
        self.memory.confirm(older.id)  # the user vouches for the older one while the agent is checking
        agent = Memory(self.store, agent="codex", clock=self.clock)
        with stale_first(self.store, {older.id: older, newer.id: newer}):
            reply = review.settle_task(agent, task_id, choice="use_new", found="saw wiki02 in DNS", certain=True)
        self.assertIn("the user decides", reply)
        self.assertEqual(("active", "user_stated"), (self.store.get(older.id).status,
                                                     self.store.get(older.id).verification))
        self.assertEqual("active", self.store.get(newer.id).status)
        self.assertEqual("open", self.store.question(question["id"])["status"])

    def test_a_report_on_an_answered_question_changes_nothing(self) -> None:
        older = self.save("The CI runner is ci01.")
        newer = self.save("The CI runner moved to ci02.")
        review.ask_conflict(self.memory, older, newer)
        [question] = self.store.open_questions(limit=5)
        review.answer(self.memory, question["id"], "keep_both")
        outcome = review.settle(self.memory, question, "use_new", by="KnowItAll2", evidence="ci02 answers")
        self.assertIn("already answered", outcome)
        self.assertEqual(["active", "active"], [self.store.get(item.id).status for item in (older, newer)])
        self.assertEqual("keep_both", self.store.question(question["id"])["answer"])


class ConcurrentWriteTests(unittest.TestCase):
    """Two processes on one database: a check and the write it allows must not let the other in between."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.alpha = make_repository(root / "alpha", "https://gitlab.example.com/team/alpha.git")
        self.gamma = make_repository(root / "gamma", "https://gitlab.example.com/team/gamma.git")
        self.beta = make_repository(root / "beta", "https://gitlab.example.com/team/beta.git")
        self.first = Store.open(root / "knowitall2.db")
        self.addCleanup(self.first.close)
        self.second = Store.open(root / "knowitall2.db")
        self.addCleanup(self.second.close)
        self.second.connection.execute("PRAGMA busy_timeout = 100")  # the other process gives up quickly
        self.memory = Memory(self.first, agent="codex", clock=Clock())
        self.other = Memory(self.second, agent="claude-code", clock=Clock())

    def test_two_moves_of_the_same_memory_leave_one_copy(self) -> None:
        text = "Beta ships with make release."
        mine = self.memory.remember(text, scope="project", project_path=self.alpha).record
        theirs = self.memory.remember(text, scope="project", project_path=self.gamma).record
        beta = self.memory.project_for(self.beta)
        waited = []
        check = self.first.find_active_duplicate

        def the_other_moves_meanwhile(content_hash: str, **options):
            found = check(content_hash, **options)
            try:
                self.other.move(theirs.id, beta)
            except sqlite3.OperationalError:
                waited.append(True)  # it has to wait until this move is done
            return found

        with mock.patch.object(self.first, "find_active_duplicate", side_effect=the_other_moves_meanwhile):
            self.memory.move(mine.id, beta)
        self.assertEqual([True], waited)
        with self.assertRaisesRegex(MemoryInputError, "already has this memory"):
            self.other.move(theirs.id, beta)
        copies = [row for row in self.first.list_active(project_id=beta.id, scope="project", limit=10)]
        self.assertEqual([mine.id], [row.id for row in copies])

    def test_a_memory_retired_during_a_move_is_not_moved(self) -> None:
        saved = self.memory.remember("Beta ships with make release.", scope="project", project_path=self.alpha)
        beta = self.memory.project_for(self.beta)
        with mock.patch.object(self.first, "move_record", return_value=False), \
                self.assertRaisesRegex(MemoryInputError, "no longer active"):
            self.memory.move(saved.record.id, beta)
        self.assertEqual([], self.first.events(kinds=["move"], limit=5))

    def test_two_processes_asking_the_same_question_ask_it_once(self) -> None:
        older = self.memory.remember("The build server is build01.", detect_project=False).record
        newer = self.memory.remember("The build server is build02.", detect_project=False).record
        waited = []

        class AskingMeanwhile:
            """The first process's connection; the other one asks just before this one adds its question."""

            def __init__(self, connection) -> None:
                self.connection = connection

            def execute(self, sql, *parameters):
                if sql.startswith("INSERT INTO questions") and not waited:
                    try:
                        waited.append(not review.ask_conflict(test.other, older, newer))
                    except sqlite3.OperationalError:
                        waited.append(True)  # it has to wait until this question is added
                return self.connection.execute(sql, *parameters)

            def __getattr__(self, name):
                return getattr(self.connection, name)

        test = self
        with mock.patch.object(self.first, "_connection", AskingMeanwhile(self.first.connection)):
            review.ask_conflict(self.memory, older, newer)
        self.assertEqual([True], waited)
        self.assertFalse(review.ask_conflict(self.other, older, newer))
        self.assertEqual(1, self.first.count_open_questions())


class StuckCheckTests(ReviewTestCase):
    def test_a_check_of_two_guesses_no_agent_did_never_becomes_the_users(self) -> None:
        older = self.save("The wiki runs on host wiki01.")
        newer = self.save("The wiki moved to host wiki02.")
        review.ask_conflict(self.memory, older, newer)
        [question] = self.store.open_questions(limit=5)
        review.start_check(self.memory, question, [older, newer], plain=None, labels=None, reason=None)
        later = "2026-10-27T12:00:00Z"
        self.assertEqual([], review.for_user(self.store, now=review._parse(later)))
        self.clock.value = later
        self.assertNotIn("for the user", self.memory.briefing(project_path=self.project))
        self.assertEqual([question["id"]], [item["id"] for item in review.in_progress(self.store,
                                                                                     now=review._parse(later))])

    def test_a_check_no_agent_did_reaches_the_user_without_a_learning_run(self) -> None:
        # Review 2026-10-04, U-M2: only a learning run moved a stale check to the user. Only a question about what
        # the user said goes to the user (2026-11-15).
        older = self.save("The wiki runs on host wiki01.", source="user")
        newer = self.save("The wiki moved to host wiki02.")
        review.ask_conflict(self.memory, older, newer)
        [question] = self.store.open_questions(limit=5)
        review.start_check(self.memory, question, [older, newer], plain=None, labels=None, reason=None)
        self.assertEqual([], review.for_user(self.store, now=review._parse("2026-09-29T12:00:00Z")))
        later = "2026-10-27T12:00:00Z"
        self.assertEqual([question["id"]], [item["id"] for item in review.for_user(self.store,
                                                                                  now=review._parse(later))])
        self.clock.value = later
        self.assertIn("1 question about this project's memories for the user",
                      self.memory.briefing(project_path=self.project))
        self.assertEqual([], review.in_progress(self.store, now=review._parse(later)))

    def test_a_conflict_with_what_the_user_wants_goes_to_the_user(self) -> None:
        # Review 2026-10-04, U-L4: an unsure model sent it to an agent unless it leaned towards the newer one.
        from knowitall2.learning.cataloguer import _user_must_decide

        wanted = self.save("Never deploy on Fridays.", kind="rule", source="user")
        guess = self.save("Deploying on Fridays is fine now.", kind="note")
        for decision in ("use_new", "keep_mine", "keep_both", None):
            with self.subTest(decision=decision):
                self.assertTrue(_user_must_decide([wanted, guess], decision))
        # What the user said about a system an agent can check (the user, 2026-10-11: context, not law).
        stated, newer, _ = self.conflict()
        self.assertFalse(_user_must_decide([stated, newer], None))
        plain = [self.save("The wiki runs on host wiki01."), self.save("The wiki moved to host wiki02.")]
        self.assertFalse(_user_must_decide(plain, "keep_both"))


class NoticeTests(ReviewTestCase):
    def test_a_question_is_raised_only_in_its_projects_chats_and_in_at_most_two(self) -> None:
        # The user, 2026-10-11: "a question or two, if they are relevant to that chat", not in every chat.
        self.conflict()
        project = self.memory.project_for(self.project).id
        other = make_repository(Path(self.temporary.name) / "beta", "https://gitlab.example.com/team/beta.git")
        self.assertNotIn("question", self.memory.briefing(project_path=other))
        notice = "1 question about this project's memories for the user"
        self.assertIn(notice, self.memory.briefing(project_path=self.project))
        listed = review.list_questions(self.memory, chat_project=project, in_chat=True)
        self.assertIn("use_new: The newer one is right", listed)
        self.assertIn("Ask them once", listed)
        self.assertIn(notice, self.memory.briefing(project_path=self.project))   # a second chat
        self.assertNotIn("question", self.memory.briefing(project_path=self.project))   # never a third
        self.assertIn("no questions about this project's memories", review.list_questions(
            self.memory, chat_project=self.memory.project_for(other).id, in_chat=True))
        self.assertIn("use_new: The newer one is right", review.list_questions(self.memory))   # the command line
        self.assertIn("no questions about this project's memories",
                      review.list_questions(self.memory, chat_project=None, in_chat=True))

    def test_a_conflict_lists_both_memories_whole(self) -> None:
        # The command line and the chat showed a short summary of each.
        tail = " It also keeps 14 nightly snapshots, mirrors them to the offsite bucket, and alerts on failure."
        stated = self.save("The build server is build01 and it builds every branch on push." + tail * 3,
                           source="user")
        newer = self.save("The build server is build02 and it builds every branch on push." + tail * 3,
                          source="observed")
        self.assertTrue(review.ask_conflict(self.memory, stated, newer))
        for listed in (review.list_questions(self.memory),
                       review.list_questions(self.memory, chat_project=self.memory.project_for(self.project).id,
                                             in_chat=True)):
            self.assertIn(f"Older [{stated.id}]: {' '.join(stated.text.split())}", listed)
            self.assertIn(f"Newer [{newer.id}]: {' '.join(newer.text.split())}", listed)

    def test_a_question_no_one_answers_stays_open_and_changes_nothing(self) -> None:
        # 2026-11-15: a question no one answered was closed after 30 days as if answered, and lost its warning.
        stated, newer, question_id = self.conflict()
        self.assertEqual(0, review.expire_unanswered(self.memory))
        self.clock.value = "2027-01-28T12:00:00Z"
        self.assertEqual(0, review.expire_unanswered(self.memory))
        self.assertEqual("open", self.store.question(question_id)["status"])
        self.assertEqual(("active", "active"), (self.store.get(stated.id).status, self.store.get(newer.id).status))
        self.assertIn("disputed", self.store.get(newer.id).tags)

    def test_a_rule_question_left_from_before_0_10_5_is_settled_as_a_note(self) -> None:
        # Review 2026-10-11, D-M2: 0.10.5 stopped asking "Should it be a rule?", but a question asked before it
        # stayed open, to be raised in the next chat about its project.
        stated, newer, conflict_id = self.conflict()
        guessed = self.save(review.UNCONFIRMED_RULE_PREFIX + "Always tag releases.", kind="note")
        said = self.save(review.UNCONFIRMED_RULE_PREFIX + "Always sign commits.", kind="note", source="user")
        for note in (guessed, said):
            self.assertTrue(review.ask_rule(self.memory, note))
        rule_questions = [review.open_question(self.store, "confirm_rule", [note.id])["id"] for note in (guessed, said)]
        self.clock.value = "2026-09-27T12:05:00Z"
        self.assertEqual(2, review.expire_unanswered(self.memory))
        self.assertEqual("open", self.store.question(conflict_id)["status"])   # a recent conflict waits
        for question_id, note in zip(rule_questions, (guessed, said)):
            question = self.store.question(question_id)
            self.assertEqual(("answered", "keep_note (settled by KnowItAll2)"), (question["status"], question["answer"]))
            record = self.store.get(note.id)
            self.assertEqual(("active", "note", note.verification), (record.status, record.kind, record.verification))
        settled = {event["details"]["question"]: event for event in self.store.events(kinds=["settle"])}
        self.assertEqual(set(rule_questions), set(settled))
        self.assertEqual([("keep_note", "KnowItAll2", [guessed.id])],
                         [(event["outcome"], event["agent"], event["record_ids"]) for event in
                          [settled[rule_questions[0]]]])
        self.assertEqual(0, review.expire_unanswered(self.memory))
        self.assertEqual(0, self.store.stats()["by_kind"].get("rule", 0))

    def test_no_questions(self) -> None:
        self.assertEqual("KnowItAll2 has no questions for the user.", review.list_questions(self.memory))
        self.assertNotIn("question", self.memory.briefing(project_path=self.project))


class InterfaceTests(ReviewTestCase):
    def test_agents_list_and_answer_questions_through_mcp(self) -> None:
        stated, newer, question_id = self.conflict()
        server = McpServer(memory_factory=lambda agent: self.memory, cwd=self.project)

        def call(name: str, **arguments) -> dict:
            return server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": name, "arguments": arguments}})["result"]

        listed = call("questions")["content"][0]["text"]
        self.assertIn(f"[{question_id}] You said", listed)
        self.assertIn("record each choice with the answer tool", listed)
        wrong = call("answer", id=question_id, choice="maybe")
        self.assertTrue(wrong["isError"])
        answered = call("answer", id=question_id, choice="use_new")
        self.assertFalse(answered["isError"])
        self.assertEqual("superseded", self.store.get(stated.id).status)

    def test_the_user_answers_from_the_command_line(self) -> None:
        home = Path(self.temporary.name) / "home"
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(home)}):
            store = Store.open(home / "knowitall2.db")
            try:
                memory = Memory(store, agent="learner")
                note = memory.remember(review.UNCONFIRMED_RULE_PREFIX + "Always tag releases.", kind="note").record
                review.ask_rule(memory, note)
            finally:
                store.close()
            code, output = self.run_cli("questions")
            self.assertEqual(0, code)
            self.assertIn("Answer with: knowitall2 answer <id> <choice>", output)
            question_id = re.search(r"\[(q-[0-9a-f]+)\]", output).group(1)
            code, output = self.run_cli("answer", question_id, "make_rule")
            self.assertEqual(0, code)
            self.assertIn("Saved your rule", output)
            code, output = self.run_cli("stats")
            self.assertIn("Open questions for you: 0", output)

    def run_cli(self, *arguments: str) -> tuple[int, str]:
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = main(list(arguments))
        return code, output.getvalue()


class HelperTests(unittest.TestCase):
    def test_a_nested_transaction_joins_the_outer_one(self) -> None:
        store = Store.in_memory()
        memory = Memory(store, clock=Clock())
        try:
            with self.assertRaises(RuntimeError), store.transaction():
                memory.remember("The NAS is nas01.")
                raise RuntimeError("abort")
            self.assertEqual(0, store.stats()["active"])
        finally:
            store.close()

    def test_keywords_prefer_frequent_meaningful_words(self) -> None:
        text = "router router router dnsmasq dnsmasq the the the 10.0.0.1 abc a1b2c3d4 about"
        self.assertEqual(["router", "dnsmasq"], keywords(text, limit=5))
        self.assertEqual(["router"], keywords(text, limit=1))


# Opens a new database in step with the other copies of itself: says "ready", waits for the go file of
# each round, then opens that round's database and says how it went.
_OPEN_TOGETHER = """
import sys
from pathlib import Path
from knowitall2.store import Store

folder, rounds = Path(sys.argv[1]), int(sys.argv[2])
for number in range(rounds):
    print("ready", flush=True)
    go = folder / f"go-{number}"
    while not go.exists():
        pass
    try:
        Store.open(folder / f"round-{number}.db").close()
        print("ok", flush=True)
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", flush=True)
"""


class StoreSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)

    def test_a_commit_that_fails_is_rolled_back_and_frees_the_database(self) -> None:
        path = self.folder / "knowitall2.db"
        store = Store.open(path)
        self.addCleanup(store.close)
        other = sqlite3.connect(str(path), timeout=0.5, isolation_level=None)
        self.addCleanup(other.close)
        # A memory fetched before its project: links are checked at COMMIT, and this one fails there.
        row = {"id": "r-1", "kind": "fact", "text": "The NAS is nas01.", "subjects": "[]", "tags": "[]",
               "scope": "project", "project_id": "prj-missing", "status": "active", "verification": "observed",
               "source_kind": "agent", "content_hash": "h-1", "created_at": "2026-10-01T12:00:00Z",
               "updated_at": "2026-10-01T12:00:00Z"}
        with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY"):
            sync.apply_pulled(store, [{"table": "records", "key": "r-1", "op": "upsert", "row": row, "seq": 7}],
                              cursor=7)
        self.assertFalse(store.connection.in_transaction)
        self.assertIsNone(store.get_meta(APPLYING_KEY))
        self.assertIsNone(store.get_meta(sync.CURSOR_KEY))
        other.execute("BEGIN IMMEDIATE")  # another process can write again
        other.execute("ROLLBACK")
        with store.transaction():
            store.set_meta("later.write", "1")
        self.assertEqual(("1",), other.execute("SELECT value FROM meta WHERE key = 'later.write'").fetchone())

    def test_several_processes_can_create_a_new_database_together(self) -> None:
        processes, rounds = 8, 3
        environment = {**os.environ, "PYTHONPATH": str(SOURCE_ROOT)}
        children = [subprocess.Popen([sys.executable, "-c", _OPEN_TOGETHER, str(self.folder), str(rounds)],
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=environment)
                    for _ in range(processes)]
        results = []
        try:
            for number in range(rounds):
                for child in children:
                    self.assertEqual("ready", child.stdout.readline().strip())
                (self.folder / f"go-{number}").touch()
                results += [child.stdout.readline().strip() for child in children]
        finally:
            for number in range(rounds):
                (self.folder / f"go-{number}").touch()  # every child finishes, even after a failure here
            for child in children:
                try:
                    child.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
                child.stdout.close()
        self.assertEqual(processes * rounds, len(results))
        self.assertEqual([], [result for result in results if result != "ok"])

    def test_creating_the_tables_starts_over_when_other_processes_keep_changing_them(self) -> None:
        def moved() -> sqlite3.OperationalError:
            error = sqlite3.OperationalError("database schema has changed")
            error.sqlite_errorcode = sqlite3.SQLITE_SCHEMA
            return error

        class Crowded(sqlite3.Connection):
            failures = 2

            def executescript(self, script):
                if self.failures:
                    self.failures -= 1
                    raise moved()
                return super().executescript(script)

        connect = sqlite3.connect
        with mock.patch("knowitall2.store.time.sleep") as slept, \
                mock.patch("knowitall2.store.sqlite3.connect",
                           lambda *args, **options: connect(*args, factory=Crowded, **options)):
            store = Store.open(self.folder / "crowded.db")
            self.addCleanup(store.close)
            self.assertEqual(2, slept.call_count)
            self.assertIsNotNone(store.get_meta("schema_version"))
            Crowded.failures = 1000
            with self.assertRaisesRegex(StoreError, "database schema has changed"):
                Store.open(self.folder / "never.db")


class CheckedReportTests(ReviewTestCase):
    """An agent's checked report counts as an observation: it may settle what the user said about a system, never
    the user's decisions, preferences or rules, the same line forget draws (review 2026-10-24, F-02)."""

    def check(self, older, newer, found: str) -> str:
        self.assertTrue(review.ask_conflict(self.memory, older, newer))
        [question] = self.store.open_questions(limit=10)
        task_id = review.start_check(self.memory, question, [older, newer], plain=None, labels=None, reason=None)
        agent = Memory(self.store, agent="codex", clock=self.clock)
        return review.settle_task(agent, task_id, choice="use_new", found=found, certain=True)

    def test_a_checked_report_never_replaces_the_users_decision(self) -> None:
        decided = self.save("We decided the lab router keeps the static address 10.20.30.1.", kind="decision",
                            source="user")
        later = self.save("The lab router takes its address from DHCP.")
        reply = self.check(decided, later, "the router shows a DHCP lease")
        self.assertIn("the user decides", reply)
        self.assertEqual(("active", "user_stated"), (self.store.get(decided.id).status,
                                                     self.store.get(decided.id).verification))
        # Nor does the report's say-so make its own side an observation.
        self.assertEqual(("active", "unverified"), (self.store.get(later.id).status,
                                                    self.store.get(later.id).verification))
        [question] = self.store.open_questions(limit=10)
        self.assertEqual("open", self.store.question(question["id"])["status"])

    def test_a_checked_report_may_correct_what_the_user_said_about_a_system(self) -> None:
        stated = self.save("The lab router is at 10.20.30.1.", source="user")
        seen = self.save("The lab router is at 10.20.30.2.")
        reply = self.check(stated, seen, "ssh 10.20.30.2 answered as the router")
        self.assertIn("Settled", reply)
        self.assertEqual(("superseded", seen.id), (self.store.get(stated.id).status,
                                                   self.store.get(stated.id).superseded_by))
        self.assertEqual("observed", self.store.get(seen.id).verification)

    def test_checked_phrase_resolves_a_conflict_with_no_freshness_promotion(self) -> None:
        old = self.save("Library, Discover, and Reading Log share the bottom bar. "
                        "Returning from the reader preserves scroll position.",
                        kind="decision", subjects=["Reading Log", "navigation"])
        accepted = self.save("Library, Discover, and My Reads share the bottom bar. "
                             "Returning from the reader preserves scroll position.",
                             kind="decision", subjects=["My Reads", "bottom bar"])
        review.ask_conflict(self.memory, old, accepted)
        question, = self.store.open_questions(limit=5)
        task = review.start_check(self.memory, question, [old, accepted], plain=None, labels=None, reason=None)
        found = "The deployed tab is named My Reads."
        reply = review.settle_task(self.memory, task, choice="use_new", found=found, certain=True)
        self.assertIn(f"use correct on [{old.id}]", reply)
        self.assertEqual("unresolved", self.store.task(task)["status"])
        old, accepted = self.store.get(old.id), self.store.get(accepted.id)
        correction = Correction(correction_version(old), (Edit("Reading Log", "My Reads", found),))
        self.clock.value = "2026-10-05T12:00:00Z"
        reply = review.settle_correction(self.memory, old.id, correction, task_id=task,
                                         accepted_version=correction_version(accepted))
        self.assertIn("Settled", reply)
        record = self.store.get(self.store.get(old.id).superseded_by)
        self.assertEqual(record.id, self.store.get(accepted.id).superseded_by)
        self.assertEqual(accepted.text, record.text)
        self.assertEqual(("My Reads", "navigation", "bottom bar"), record.subjects)
        self.assertEqual((old.verification, old.confirmed_at), (record.verification, record.confirmed_at))
        self.assertEqual(1, self.store.stats()["active"])
        self.assertNotEqual("open", self.store.question(question["id"])["status"])
        self.assertEqual("done", self.store.task(task)["status"])

    def test_scoped_settlement_rolls_back_if_it_cannot_close_the_conflict(self) -> None:
        old = self.save("The private tab is Reading Log. The other tabs are Library and Discover.", source="observed")
        accepted = self.save("The private tab is My Reads. The other tabs are Library and Discover.",
                             source="observed")
        review.ask_conflict(self.memory, old, accepted)
        question, = self.store.open_questions(limit=5)
        task = review.start_check(self.memory, question, [old, accepted], plain=None, labels=None, reason=None)
        old, accepted = self.store.get(old.id), self.store.get(accepted.id)
        found = "The deployed tab is named My Reads."
        correction = Correction(correction_version(old), (Edit("Reading Log", "My Reads", found),))
        with mock.patch.object(self.store, "close_question", return_value=False):
            with self.assertRaisesRegex(MemoryInputError, "already answered"):
                review.settle_correction(self.memory, old.id, correction, task_id=task,
                                         accepted_version=correction_version(accepted))
        self.assertEqual(2, self.store.stats()["active"])
        self.assertEqual((old, accepted), (self.store.get(old.id), self.store.get(accepted.id)))
        self.assertEqual("open", self.store.question(question["id"])["status"])

    def test_scoped_settlement_uses_the_same_user_authority_rule(self) -> None:
        old = self.save("Use Indigo for the toolbar. Leave the sidebar in the default theme.",
                        kind="decision", source="user")
        accepted = self.save("Use Blue for the toolbar.", kind="decision")
        review.ask_conflict(self.memory, old, accepted)
        question, = self.store.open_questions(limit=5)
        task = review.start_check(self.memory, question, [old, accepted], plain=None, labels=None, reason=None)
        old, accepted = self.store.get(old.id), self.store.get(accepted.id)
        found = "The deployed toolbar is Blue."
        with self.assertRaisesRegex(MemoryInputError, "user's own words"):
            review.settle_correction(self.memory, old.id,
                                     Correction(correction_version(old), (Edit("Indigo", "Blue", found),)),
                                     task_id=task, accepted_version=correction_version(accepted))
        self.assertEqual((old, accepted), (self.store.get(old.id), self.store.get(accepted.id)))
        self.assertEqual("open", self.store.question(question["id"])["status"])

    def test_scoped_settlement_refuses_an_edit_outside_an_existing_accepted_statement(self) -> None:
        self.assert_correction_keeps_conflict_open(
            "Export tab is Summary. The active Export tab is Reports. The glossary says Old Label.",
            "Export tab is Summary.",
            Edit("Old Label", "Summary", "The deployed Export tab is Summary."),
        )

    def test_scoped_settlement_refuses_an_obsolete_reference_after_the_edited_statement(self) -> None:
        self.assert_correction_keeps_conflict_open(
            "Export tab is Reports. Totals are on Reports.",
            "Export tab is Summary.",
            Edit("is Reports", "is Summary", "The deployed Export tab is Summary."),
        )

    def test_scoped_settlement_refuses_a_batch_with_an_edit_outside_the_resulting_statement(self) -> None:
        self.assert_correction_keeps_conflict_open(
            "Export tab is Reports. The glossary says Old Label.",
            "Export tab is Summary.",
            Edit("is Reports", "is Summary", "The deployed Export tab is Summary."),
            Edit("Old Label", "Summary", "The glossary now shows Summary."),
        )

    def test_scoped_settlement_cannot_close_a_conflict_by_fixing_a_typo_in_another_claim(self) -> None:
        self.assert_correction_keeps_conflict_open(
            "The active Export tab is Reports. Export tab is Summery.",
            "Export tab is Summary.",
            Edit("Summery", "Summary", "The deployed Export tab is Summary."),
        )

    def test_scoped_settlement_leaves_shorter_accepted_memory_open_with_unrelated_details(self) -> None:
        self.assert_correction_keeps_conflict_open(
            "Export tab is Reports. Totals are on Ledger.",
            "Export tab is Summary.",
            Edit("Reports", "Summary", "The deployed Export tab is Summary."),
        )

    def test_scoped_settlement_keeps_stronger_accepted_memory_without_creating_a_duplicate(self) -> None:
        old = self.save("Export tab is Reports.", source="observed")
        accepted = self.save("Export tab is Summary.", source="user")
        self.assertTrue(review.ask_conflict(self.memory, old, accepted))
        question, = self.store.open_questions(limit=2)
        task = review.start_check(self.memory, question, [old, accepted], plain=None, labels=None, reason=None)
        old, accepted = self.store.get(old.id), self.store.get(accepted.id)
        edit = Edit("Reports", "Summary", "The deployed Export tab is Summary.")
        with self.assertRaisesRegex(MemoryInputError, "needs to remain separate"):
            review.settle_correction(self.memory, old.id, Correction(correction_version(old), (edit,)),
                                     task_id=task, accepted_version=correction_version(accepted))
        self.assertEqual((old, accepted), (self.store.get(old.id), self.store.get(accepted.id)))
        self.assertEqual(2, self.store.stats()["active"])
        self.assertEqual("open", self.store.question(question["id"])["status"])
        self.assertEqual("open", self.store.task(task)["status"])

    def assert_correction_keeps_conflict_open(self, base: str, good: str, *edits: Edit) -> None:
        old = self.save(base, source="observed")
        accepted = self.save(good, source="observed")
        self.assertTrue(review.ask_conflict(self.memory, old, accepted))
        question, = self.store.open_questions(limit=2)
        task = review.start_check(self.memory, question, [old, accepted], plain=None, labels=None, reason=None)
        old, accepted = self.store.get(old.id), self.store.get(accepted.id)
        with self.assertRaisesRegex(MemoryInputError, "full accepted memory"):
            review.settle_correction(self.memory, old.id, Correction(correction_version(old), edits),
                                     task_id=task, accepted_version=correction_version(accepted))
        self.assertEqual((old, accepted), (self.store.get(old.id), self.store.get(accepted.id)))
        self.assertEqual("open", self.store.question(question["id"])["status"])
        self.assertEqual("open", self.store.task(task)["status"])


if __name__ == "__main__":
    unittest.main()
