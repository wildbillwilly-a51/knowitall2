"""Links from memories to conversations, and the two ways to delete a conversation, shared memories included."""

import json
import os
import sqlite3
import unittest
from datetime import timedelta
from unittest import mock

import _support  # noqa: F401
from _chats import NOW, ClaudeChat, CodexChat, at
from test_connected import TwoComputers
from test_conversation_store import HistoryCase

from knowitall2 import connected, conversation_delete, conversation_settings, conversation_work, journal
from knowitall2.conversation_store import Archive
from knowitall2.conversations import Source
from knowitall2.learning import moments
from knowitall2.learning.learner import learn
from knowitall2.learning.provenance import SOURCE
from knowitall2.learning.state import LearnerSettings, LearnerState
from knowitall2.memory import Memory
from knowitall2.store import ERASED_TEXT, Store


def family(chat) -> str:
    return Source(chat.agent, chat.session, chat.path.name).family


def learned(store, chat, text: str, quote: str, *, outcome: str = "saved", known: str | None = None) -> str:
    """What the learner leaves when it saves ``text`` from ``chat``: the memory, its origin and the journal entry."""

    memory = known or Memory(store, agent="learner").remember(
        text, detect_project=False, session=chat.session).record.id
    source = {"version": 1, "path": str(chat.path), "session": chat.session, "start": [0, 0],
              "end": [chat.path.stat().st_size, 0], "fingerprint": "f", "events": []}
    if known is None:
        store.set_meta(SOURCE + memory, json.dumps(source))
    journal.record(store, "candidate", text, outcome=outcome, agent=chat.agent, session=chat.session, run="r",
                   record_ids=[memory], details={"result": outcome, "evidence": quote, "source": source, "subjects": [quote],
                                                 "said_at": at(chat.minute)})
    return memory


class KnowledgeCase(HistoryCase):
    def setUp(self) -> None:
        super().setUp()
        self.turn_on()

    def delete(self, chat, *, with_knowledge: bool) -> conversation_delete.Plan:
        return conversation_delete.delete(self.archive, self.store, family(chat), chat.agent, chat.session,
                                          with_knowledge=with_knowledge)


    def learn_nothing(self, chat) -> object:
        """What learning makes of a chat no model may be asked about."""

        extractor = mock.Mock(side_effect=AssertionError("no model may be asked"))
        return self.learn_with(chat, extractor)

    def learn_with(self, chat, extractor, **options) -> object:
        return learn(logs=[chat.path], state=LearnerState(self.root / "state.json"), settings=LearnerSettings(enabled=True),
                     memory_factory=lambda: Memory(self.store, agent="learner"), extractor=extractor, dry_run=False,
                     right_away=True, **options)


class LinkTests(KnowledgeCase):
    def test_a_learned_memory_opens_the_passage_it_came_from(self) -> None:
        for make in (ClaudeChat, CodexChat):
            with self.subTest(agent=make.agent):
                chat = make(self.root)
                chat.user("The  tape robot is\nin rack 7, please note")
                memory = learned(self.store, chat, f"The tape robot of {make.agent} is in rack 7.", "tape robot is in rack 7")
                self.assertEqual(1, self.work().linked)
                row, = self.archive.supports([memory])
                self.assertTrue(row["opens"])
                self.assertIn("rack 7", row["body"])
                self.assertEqual(("supports", 1, "tape robot is in rack 7"), (row["relation"], row["exact"], row["quote"]))
                self.assertEqual(0, self.work().linked)

    def test_a_repeated_quote_or_one_only_a_command_printed_is_kept_but_no_passage_is_guessed(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("use port 8443")
        chat.says("I will use port 8443")
        chat.runs("netstat", "listening on 9999")
        twice = learned(self.store, chat, "The service uses port 8443.", "use port 8443")
        printed = learned(self.store, chat, "Something listens on 9999.", "listening on 9999")
        self.work()
        for memory, exact in ((twice, 0), (printed, 1)):
            row, = self.archive.supports([memory])
            self.assertEqual((0, exact), (row["opens"], row["exact"]))
            self.assertTrue(row["quote"])

    def test_a_direct_save_is_tied_to_where_it_was_made_and_is_no_proof(self) -> None:
        memory = Memory(self.store, agent="codex").remember("The robot is in rack 7.", detect_project=False).record.id
        for chat in (ClaudeChat(self.root), CodexChat(self.root)):
            chat.user("remember the robot's rack")
            chat.saves(memory)
        self.work()
        rows = self.archive.supports([memory])
        self.assertEqual(["saved", "saved"], [row["relation"] for row in rows])
        self.assertTrue(all(row["opens"] for row in rows))

    def test_the_quote_outlives_the_chats_text(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 7")
        memory = learned(self.store, chat, "The robot is in rack 7.", "robot is in rack 7")
        self.work()
        self.work(now=NOW + timedelta(days=400))
        self.assertEqual([], self.words())
        row, = self.archive.supports([memory])
        self.assertEqual((0, "robot is in rack 7"), (row["opens"], row["quote"]))
        self.assertFalse(self.archive.source_deleted(memory))

    def test_what_was_said_before_history_was_on_is_not_quoted(self) -> None:
        chat = ClaudeChat(self.root)
        chat.minute = -600
        chat.user("the robot is in rack 7")
        memory = learned(self.store, chat, "The robot is in rack 7.", "robot is in rack 7")
        chat.minute = 5
        chat.user("something else now")
        self.work()
        self.assertEqual(["something else now"], self.words())
        self.assertEqual([], self.archive.supports([memory]))

    def test_a_quote_that_may_come_from_a_withheld_answer_is_not_kept(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("how many are down?")
        chat.runs("knowitall2 source read librenms", "[knowitall2 live read: not kept] four switches down")
        chat.says("Quite a few of them")
        memory = learned(self.store, chat, "Quite a few switches fail.", "Quite a few of them")
        self.work()
        self.assertEqual([], self.archive.supports([memory]))


class DeleteTests(KnowledgeCase):
    def test_conversation_only_removes_every_word_of_it_and_keeps_the_memory(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the marmalade robot is in rack 7")
        memory = learned(self.store, chat, "The robot is in rack 7.", "the marmalade robot is in rack 7")
        self.work()
        self.delete(chat, with_knowledge=False)
        self.assertEqual("active", self.store.get(memory).status)
        self.assertEqual([], self.archive.supports([memory]))
        self.assertTrue(self.archive.source_deleted(memory))
        self.assertEqual([], self.archive.find("marmalade"))
        self.assertNotIn("marmalade", json.dumps([dict(row) for row in self.store.connection.execute(
            "SELECT summary, details FROM events")]))
        chat.user("marmalade again")
        self.work()
        self.assertEqual([], self.words())
        self._archive.close()
        self.assert_nowhere_on_disk("marmalade")

    def test_with_knowledge_erases_only_what_this_chat_alone_supports(self) -> None:
        chat, other = ClaudeChat(self.root), CodexChat(self.root)
        chat.user("the robot is in rack 7 and the marmalade is in rack 9")
        other.user("yes, the robot is in rack 7")
        alone = learned(self.store, chat, "The marmalade is in rack 9.", "marmalade is in rack 9")
        both = learned(self.store, chat, "The robot is in rack 7.", "robot is in rack 7")
        learned(self.store, other, "The robot is in rack 7.", "robot is in rack 7", outcome="already known", known=both)
        before = Memory(self.store, agent="codex").remember("Racks are numbered from 1.", detect_project=False).record.id
        learned(self.store, chat, "Racks are numbered from 1.", "in rack 9", outcome="already known", known=before)
        vouched = learned(self.store, chat, "There is a rack 9.", "rack 9")
        Memory(self.store, agent="user").confirm(vouched)
        saved = Memory(self.store, agent="codex").remember("Marmalade is stored.", detect_project=False).record.id
        chat.saves(saved)
        self.work()
        decided = conversation_delete.plan(self.archive, self.store, family(chat), chat.agent, chat.session)
        self.assertEqual("The marmalade is in rack 9.", self.store.get(alone).text)   # a plan changes nothing
        self.assertEqual({alone, saved}, {item[0] for item in decided.erase})
        self.assertEqual({both, before, vouched}, {item[0] for item in decided.keep})
        self.delete(chat, with_knowledge=True)
        self.assertEqual((ERASED_TEXT, "retired"), (self.store.get(alone).text, self.store.get(alone).status))
        self.assertEqual(["active"] * 3, [self.store.get(item).status for item in (both, before, vouched)])
        self.assertEqual(1, len(self.archive.supports([both])))
        dumped = "\n".join(self.store.connection.iterdump())
        self.assertNotIn("marmalade", dumped.casefold())

    def test_a_branch_is_a_copy_and_not_a_second_source(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 7")
        fork = chat.branch(self.root, upto=1)
        fork.says("carrying on")
        memory = learned(self.store, chat, "The robot is in rack 7.", "robot is in rack 7")
        learned(self.store, fork, "The robot is in rack 7.", "robot is in rack 7", outcome="already known", known=memory)
        self.work()
        decided = self.delete(chat, with_knowledge=True)
        self.assertEqual(1, decided.branches)
        self.assertEqual(ERASED_TEXT, self.store.get(memory).text)
        self.assertEqual(["carrying on"], self.words())
        # Nor does a later branch bring the deleted messages back.
        chat.branch(self.root, upto=1).says("a third")
        self.work()
        self.assertEqual({"carrying on"}, set(self.words()))

    def test_what_a_deleted_correction_replaced_is_current_again(self) -> None:
        first, second = ClaudeChat(self.root), ClaudeChat(self.root)
        first.user("the robot is in rack 6")
        second.user("the robot is in rack 7 now")
        old = learned(self.store, first, "The robot is in rack 6.", "robot is in rack 6")
        new = learned(self.store, second, "The robot is in rack 7 now.", "robot is in rack 7")
        self.store.supersede(old, new, now=journal.utc_now(), reason="newer")
        self.work()
        decided = self.delete(second, with_knowledge=True)
        self.assertEqual([old], [item[0] for item in decided.restore])
        self.assertEqual("active", self.store.get(old).status)
        self.assertEqual(ERASED_TEXT, self.store.get(new).text)

    def test_an_earlier_wording_from_the_same_chat_goes_too_and_so_does_a_question_about_it(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("marmalade robot in rack 6, no, 7")
        old = learned(self.store, chat, "The marmalade robot is in rack 6.", "robot in rack 6")
        new = learned(self.store, chat, "The marmalade robot is in rack 7.", "marmalade robot")
        self.store.supersede(old, new, now=journal.utc_now(), reason="newer")
        self.store.add_question(question_id="q-1", kind="still_true", prompt="Is the marmalade robot there?",
                                record_ids=[new], options=[{"key": "keep", "label": "Keep marmalade"},
                                                           {"key": "forget", "label": "Forget"}], now=journal.utc_now())
        self.work()
        moments.add_news({"status": "done", "sessions_learned": [chat.session], "saved": [{"id": new, "text": "marmalade"}]})
        moments.add_news({"status": "done", "sessions_learned": ["another", chat.session],
                          "saved": [{"id": new, "text": "marmalade"}, {"id": "k-1", "text": "other"}]})
        self.delete(chat, with_knowledge=True)
        self.assertEqual([[{"id": "k-1", "text": "other"}]], [item["saved"] for item in moments.news()])
        self.assertEqual([ERASED_TEXT] * 2, [self.store.get(item).text for item in (old, new)])
        self.assertEqual([], self.store.open_questions(limit=5))
        self.assertNotIn("marmalade", "\n".join(self.store.connection.iterdump()).casefold())
        self.store.close()
        for path in (self.root / "home").glob("knowitall2.db"):
            self.assertNotIn(b"marmalade", path.read_bytes().lower())

    def test_an_interrupted_deletion_is_finished_by_the_next_pass(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 7")
        memory = learned(self.store, chat, "The robot is in rack 7.", "robot is in rack 7")
        self.work()
        with mock.patch.object(Store, "erase", side_effect=OSError("stopped")):
            with self.assertRaises(OSError):
                self.delete(chat, with_knowledge=True)
        self.assertEqual("active", self.store.get(memory).status)
        self.assertEqual(1, self.learn_nothing(chat).not_recorded)   # nothing learns from it meanwhile
        self.work()
        self.assertEqual(ERASED_TEXT, self.store.get(memory).text)
        self.assertEqual([], self.words())

    def replaced(self) -> tuple:
        """A memory from one chat, and the newer one from a second chat that took its place."""

        first, second = ClaudeChat(self.root), ClaudeChat(self.root)
        first.user("the robot is in rack 6")
        second.user("the robot is in rack 7 now")
        old = learned(self.store, first, "The robot is in rack 6.", "robot is in rack 6")
        new = learned(self.store, second, "The robot is in rack 7 now.", "robot is in rack 7")
        self.store.supersede(old, new, now=journal.utc_now(), reason="newer")
        self.work()
        return second, old, new

    def test_what_a_deleted_memory_had_replaced_comes_back_also_after_an_interruption(self) -> None:
        for stop in (None, (Store, "erase"), (Archive, "drop")):
            with self.subTest(stop=stop):
                chat, old, new = self.replaced()
                if stop:
                    with mock.patch.object(*stop, side_effect=OSError("stopped")), self.assertRaises(OSError):
                        self.delete(chat, with_knowledge=True)
                    self.work()
                else:
                    self.delete(chat, with_knowledge=True)
                self.assertEqual(("active", ERASED_TEXT), (self.store.get(old).status, self.store.get(new).text))
                self.assertEqual([], self.archive.deletions())
                self.store.retire(old, reason="next round", now=journal.utc_now())

    def test_a_memory_confirmed_between_an_interrupted_deletion_and_its_end_is_kept(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 7")
        memory = learned(self.store, chat, "The robot is in rack 7.", "robot is in rack 7")
        self.work()
        with mock.patch.object(Store, "erase", side_effect=OSError("stopped")), self.assertRaises(OSError):
            self.delete(chat, with_knowledge=True)
        Memory(self.store, agent="user").confirm(memory)
        self.work()
        self.work()
        self.assertEqual("The robot is in rack 7.", self.store.get(memory).text)
        self.assertEqual(0, conversation_delete.pending(self.archive))

    def test_a_chat_from_before_the_history_supports_a_memory_too(self) -> None:
        older, chat = ClaudeChat(self.root, start=-600), ClaudeChat(self.root)
        older.user("yes the robot is in rack 7")
        chat.user("the robot is in rack 7")
        memory = learned(self.store, chat, "The robot is in rack 7.", "robot is in rack 7")
        learned(self.store, older, "The robot is in rack 7.", "robot is in rack 7", outcome="already known", known=memory)
        self.work()
        decided = self.delete(chat, with_knowledge=True)
        self.assertEqual([(memory, "another conversation supports it too")], [(item[0], item[2]) for item in decided.keep])

    def test_a_branch_that_repeats_a_memory_is_no_second_source(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 7")
        memory = learned(self.store, chat, "The robot is in rack 7.", "robot is in rack 7")
        fork = chat.branch(self.root, upto=1)
        fork.says("ok")
        learned(self.store, fork, "The robot is in rack 7.", "robot is in rack 7", outcome="already known", known=memory)
        self.work()
        self.assertEqual([memory], [item[0] for item in self.delete(chat, with_knowledge=True).erase])

    def test_what_the_journal_forgets_after_90_days_still_counts(self) -> None:
        chat, other = ClaudeChat(self.root), ClaudeChat(self.root, start=-600)
        chat.user("the robot is in rack 6 and has 24 slots")
        other.user("it has 24 slots")
        rack = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
        slots = learned(self.store, chat, "The robot has 24 slots.", "24 slots")
        Memory(self.store, agent="user", clock=lambda: at(30)).confirm(rack)   # while the chat went on
        learned(self.store, other, "The robot has 24 slots.", "24 slots", outcome="already known", known=slots)
        chat.minute = 60
        chat.user("and later on")
        self.work(now=NOW + timedelta(hours=2))
        self.store.prune_events(before="2099-01-01T00:00:00Z")
        self.assertEqual({(rack, "you confirmed it yourself, apart from this conversation"),
                          (slots, "another conversation supports it too")},
                         {(item[0], item[2]) for item in self.delete(chat, with_knowledge=True).keep})

    def test_a_branchs_own_words_count_before_the_next_pass_links_them(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 6")
        fork = chat.branch(self.root, upto=1)
        fork.says("ok")
        memory = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
        self.work()
        fork.user("I checked again and the robot is in rack 6 indeed")
        learned(self.store, fork, "The robot is in rack 6.", "I checked again", outcome="already known", known=memory)
        self.assertEqual([memory], [item[0] for item in self.delete(chat, with_knowledge=True).keep])

    def test_a_confirmation_on_another_computer_counts_also_when_the_chat_went_on(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 6")
        memory = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
        self.store.confirm(memory, verification="user_stated", now=at(30))   # as it arrives by a sync: no activity here
        chat.minute = 60
        chat.user("and later on")
        self.work(now=NOW + timedelta(hours=2))
        self.assertEqual([memory], [item[0] for item in self.delete(chat, with_knowledge=True).keep])

    def test_a_memory_an_agent_saved_on_purpose_in_another_chat_is_kept(self) -> None:
        chat, other = ClaudeChat(self.root), ClaudeChat(self.root)
        chat.user("the robot is in rack 6")
        other.user("please remember that the robot is in rack 6")
        memory = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
        other.tool("mcp__knowitall2__remember", {"text": "x"}, f"Already known as [{memory}]; marked as confirmed.")
        self.work()
        self.assertEqual([memory], [item[0] for item in self.delete(chat, with_knowledge=True).keep])

    def test_a_memory_saved_on_purpose_in_a_chat_not_recorded_is_not_erased_with_another(self) -> None:
        chat, other = ClaudeChat(self.root), ClaudeChat(self.root)
        chat.user("remember that the robot is in rack 6")
        other.user("the robot is in rack 6 as we know")
        memory = Memory(self.store, agent="claude-code").remember("The robot is in rack 6.", detect_project=False,
                                                                  session=chat.session).record.id
        learned(self.store, other, "The robot is in rack 6.", "robot is in rack 6", outcome="already known", known=memory)
        chat.user("Don't record this chat.")
        self.work()
        self.delete(other, with_knowledge=True)
        self.assertEqual("The robot is in rack 6.", self.store.get(memory).text)

    def two_that_teach_it(self, first: int = 10, second: int = 40):
        """A chat that taught a memory and a later one that said it again, which dates the memory; both were read."""

        chat, other = ClaudeChat(self.root), ClaudeChat(self.root)
        chat.minute, other.minute = first, second
        chat.user("the robot is in rack 6")
        other.user("the robot is in rack 6 as we know")
        memory = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
        learned(self.store, other, "The robot is in rack 6.", "robot is in rack 6", outcome="already known", known=memory)
        self.store.set_confirmation(memory, verification="observed", confirmed_at=at(other.minute), now=at(other.minute))
        self.work(now=NOW + timedelta(hours=2))
        return chat, other, memory

    def test_a_memory_goes_with_the_last_chat_that_taught_it_in_either_order(self) -> None:
        for turned in (False, True):
            for long_after in (False, True):
                with self.subTest(turned=turned, long_after=long_after):
                    chat, other, memory = self.two_that_teach_it()
                    if long_after:
                        self.store.prune_events(before="2099-01-01T00:00:00Z")
                    first, last = (other, chat) if turned else (chat, other)
                    self.assertEqual([memory], [item[0] for item in self.delete(first, with_knowledge=True).keep])
                    self.assertEqual([memory], [item[0] for item in self.delete(last, with_knowledge=True).erase])
                    self.assertEqual(ERASED_TEXT, self.store.get(memory).text)

    def test_a_chat_not_recorded_does_not_keep_what_was_only_learned_from_it(self) -> None:
        for turned in (False, True):
            with self.subTest(turned=turned):
                chat, other, memory = self.two_that_teach_it()
                asked, deleted = (other, chat) if turned else (chat, other)
                asked.minute = 70
                asked.user("Don't record this chat.")
                self.work(now=NOW + timedelta(hours=2))
                self.assertEqual("active", self.store.get(memory).status)   # the other one still supports it
                self.assertEqual([memory], [item[0] for item in self.delete(deleted, with_knowledge=True).erase])

    def test_a_memory_is_taken_back_when_both_chats_that_taught_it_ask(self) -> None:
        chat, other, memory = self.two_that_teach_it()
        for one, status in ((chat, "active"), (other, "retired")):
            one.minute = 70
            one.user("Don't record this chat.")
            self.work(now=NOW + timedelta(hours=2))
            self.assertEqual(status, self.store.get(memory).status)
        conversation_delete.include(self.store, other.session)
        self.assertEqual("active", self.store.get(memory).status)

    def test_a_request_long_after_still_takes_back_what_was_learned(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 6")
        memory = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
        self.store.set_confirmation(memory, verification="user_stated", confirmed_at=at(chat.minute), now=at(chat.minute))
        self.work()
        self.store.prune_events(before="2099-01-01T00:00:00Z")
        chat.user("Don't record this chat.")
        self.work()
        self.assertEqual("retired", self.store.get(memory).status)

    def test_a_save_on_purpose_counts_before_its_chat_was_read(self) -> None:
        chat, other = ClaudeChat(self.root), ClaudeChat(self.root)
        chat.user("the robot is in rack 6")
        memory = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
        self.work()
        other.minute = 30
        other.user("please save where the robot is")
        Memory(self.store, agent="codex", clock=lambda: at(other.minute + 2)).remember("The robot is in rack 6.",
                                                                                   detect_project=False)
        other.tool("mcp__knowitall2__remember", {"text": "x"}, f"Already known as [{memory}]; marked as confirmed.")
        self.assertEqual([memory], [item[0] for item in self.delete(chat, with_knowledge=True).keep])
        self.work(now=NOW + timedelta(hours=2))
        self.assertEqual([memory], [item[0] for item in self.delete(other, with_knowledge=True).erase])

    def test_a_save_on_purpose_in_the_deleted_chat_itself_does_not_keep_it(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 6")
        memory = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
        self.work()
        chat.minute = 30
        Memory(self.store, agent="claude-code", clock=lambda: at(chat.minute + 2)).remember("The robot is in rack 6.",
                                                                                      detect_project=False, source="user")
        chat.tool("mcp__knowitall2__remember", {"text": "x"}, f"Already known as [{memory}]; marked as confirmed.")
        self.assertEqual([memory], [item[0] for item in self.delete(chat, with_knowledge=True).erase])

    def on_purpose(self, chat, *, known: str | None = None, seconds: float = 1) -> str:
        """An agent saves the fact on purpose in ``chat``: the memory, the journal's entry and the answer in the log."""

        moment = at(chat.minute + 2 - seconds / 60)
        memory = Memory(self.store, agent="claude-code", clock=lambda: moment).remember(
            "The robot is in rack 6.", detect_project=False).record.id
        chat.tool("mcp__knowitall2__remember", {"text": "x"},
                  f"Already known as [{memory}]; marked as confirmed." if known else f"Saved [{memory}] (fact, global).")
        return memory

    def test_a_request_leaves_what_was_also_saved_on_purpose(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 6")
        memory = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
        chat.user("Remember that")
        self.on_purpose(chat, known=memory)
        self.work()
        chat.user("Don't record this chat.")
        self.work()
        self.assertEqual("active", self.store.get(memory).status)

    def test_a_memory_saved_on_purpose_goes_with_its_chat_also_before_that_was_read(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("remember that the robot is in rack 6")
        self.work()
        memory = self.on_purpose(chat)
        self.assertEqual([memory], [item[0] for item in self.delete(chat, with_knowledge=True).erase])

    def test_a_memory_first_saved_on_purpose_goes_with_the_last_chat_too(self) -> None:
        for turned in (False, True):
            for how in ("learned", "saved"):
                with self.subTest(turned=turned, how=how):
                    chat, other = ClaudeChat(self.root), ClaudeChat(self.root)
                    other.minute = 30
                    chat.user("remember that the robot is in rack 6")
                    memory = self.on_purpose(chat)
                    other.user("the robot is in rack 6 as we know")
                    if how == "saved":
                        self.on_purpose(other, known=memory)
                    else:
                        learned(self.store, other, "The robot is in rack 6.", "robot is in rack 6",
                                outcome="already known", known=memory)
                    self.work(now=NOW + timedelta(hours=2))
                    first, last = (other, chat) if turned else (chat, other)
                    self.assertEqual([memory], [item[0] for item in self.delete(first, with_knowledge=True).keep])
                    self.assertEqual([memory], [item[0] for item in self.delete(last, with_knowledge=True).erase])

    def test_a_memory_is_taken_back_when_one_chat_is_deleted_and_the_other_asks(self) -> None:
        for turned in (False, True):
            with self.subTest(turned=turned):
                chat, other, memory = self.two_that_teach_it()
                deleted, asks = (other, chat) if turned else (chat, other)
                self.delete(deleted, with_knowledge=True)
                asks.minute = 70
                asks.user("Don't record this chat.")
                self.work(now=NOW + timedelta(hours=2))
                self.assertEqual("retired", self.store.get(memory).status)

    def test_one_answer_does_not_explain_two_saves(self) -> None:
        for long_after in (False, True):
            with self.subTest(long_after=long_after):
                chat, other = ClaudeChat(self.root), ClaudeChat(self.root)
                chat.user("the robot is in rack 6")
                memory = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
                self.work()
                other.minute = chat.minute = 30
                self.on_purpose(chat, known=memory, seconds=1)
                Memory(self.store, agent="codex", clock=lambda: at(chat.minute - 36 / 60)).remember(
                    "The robot is in rack 6.", detect_project=False)   # its chat's log is never read
                if long_after:
                    self.work(now=NOW + timedelta(hours=2))
                    self.store.prune_events(before="2099-01-01T00:00:00Z")
                self.assertEqual([memory], [item[0] for item in self.delete(chat, with_knowledge=True).keep])

    def test_a_branch_that_copied_a_save_does_not_keep_it(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("please remember that the robot is in rack 6")
        memory = Memory(self.store, agent="claude-code", clock=lambda: at(chat.minute)).remember(
            "The robot is in rack 6.", detect_project=False).record.id
        chat.tool("mcp__knowitall2__remember", {"text": "x"}, f"Saved [{memory}] (fact, global).")
        branch = chat.branch(self.root, len(chat.rows))
        branch.says("the branch goes on")
        self.work()
        self.assertEqual([memory], [item[0] for item in self.delete(chat, with_knowledge=True).erase])

    def test_a_request_spares_a_memory_confirmed_long_ago(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 6")
        memory = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
        Memory(self.store, agent="user").confirm(memory)
        self.work()
        self.store.prune_events(before="2099-01-01T00:00:00Z")
        chat.user("Don't record this chat.")
        self.work()
        self.assertEqual("active", self.store.get(memory).status)

    def test_a_chat_that_contradicts_a_memory_does_not_support_it(self) -> None:
        chat, other = ClaudeChat(self.root), ClaudeChat(self.root)
        chat.user("the robot is in rack 6")
        other.user("the robot is in rack 7 now")
        old = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
        new = Memory(self.store, agent="learner").remember("The robot is in rack 7 now.", detect_project=False,
                                                          session=other.session).record.id
        self.store.supersede(old, new, now=journal.utc_now(), reason="newer")
        journal.record(self.store, "candidate", "The robot is in rack 7 now.", outcome="updated", agent=other.agent,
                       session=other.session, run="r", record_ids=[new, old], details={"evidence": "in rack 7"})
        self.work()
        self.assertEqual([old], [item[0] for item in self.delete(chat, with_knowledge=True).erase])
        self.assertEqual("active", self.store.get(new).status)

    def test_a_memory_goes_with_the_last_chat_that_taught_it_but_not_if_one_was_deleted_alone(self) -> None:
        for first_with_knowledge in (True, False):
            with self.subTest(first_with_knowledge=first_with_knowledge):
                first, second = ClaudeChat(self.root), ClaudeChat(self.root)
                for chat in (first, second):
                    chat.user("the robot is in rack 6")
                text = f"The robot is in rack 6 ({first_with_knowledge})."
                memory = learned(self.store, first, text, "robot is in rack 6")
                learned(self.store, second, text, "robot is in rack 6", outcome="already known", known=memory)
                self.work()
                self.assertEqual([], self.delete(first, with_knowledge=first_with_knowledge).erase)
                self.delete(second, with_knowledge=True)
                self.assertEqual(ERASED_TEXT if first_with_knowledge else text, self.store.get(memory).text)

    def test_what_was_learned_after_the_last_pass_goes_too(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("hello there")
        self.work()
        chat.minute = 20
        chat.user("the robot is in rack 6")
        memory = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
        self.store.set_confirmation(memory, verification="user_stated", confirmed_at=at(chat.minute), now=at(chat.minute))
        self.assertEqual([memory], [item[0] for item in self.delete(chat, with_knowledge=True).erase])

    def test_a_confirmation_still_counts_when_the_journal_no_longer_holds_it(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 6")
        memory = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
        self.store.confirm(memory, verification="user_stated", now="2026-12-25T00:00:00Z")
        self.work()
        self.store.prune_events(before="2099-01-01T00:00:00Z")
        decided = self.delete(chat, with_knowledge=True)
        self.assertEqual([(memory, "it was confirmed apart from what this conversation says")],
                         [(item[0], item[2]) for item in decided.keep])

    def test_what_maintenance_combined_goes_only_when_all_of_it_came_from_the_chat(self) -> None:
        chat, other = ClaudeChat(self.root), ClaudeChat(self.root)
        chat.user("the robot is in rack 6 and has 24 slots and 2 drives")
        other.user("the robot is made by Quantum")
        rack = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
        slots = learned(self.store, chat, "The robot has 24 slots.", "24 slots")
        drives = learned(self.store, chat, "The robot has 2 drives.", "2 drives")
        maker = learned(self.store, other, "The robot is made by Quantum.", "made by Quantum")

        def combined(text: str, *made_of: str, agent: str = "maintenance") -> str:
            result = Memory(self.store, agent=agent).remember(text, detect_project=False).record.id
            for memory in made_of:
                self.store.supersede(memory, result, now=journal.utc_now(), reason="combined")
            return result

        only = combined("The robot is in rack 6 and has 24 slots.", rack, slots)
        mixed = combined("The robot made by Quantum has 2 drives.", drives, maker)
        self.work()
        decided = self.delete(chat, with_knowledge=True)
        self.assertEqual({rack, slots, drives, only}, {item[0] for item in decided.erase})
        self.assertEqual([mixed], [item[0] for item in decided.keep])
        self.assertEqual("active", self.store.get(mixed).status)

    def test_what_someone_saved_on_purpose_instead_of_a_memory_is_kept(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 6")
        memory = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
        saved = Memory(self.store, agent="codex").remember("The robot moved to rack 9.", detect_project=False).record.id
        self.store.supersede(memory, saved, now=journal.utc_now(), reason="moved")
        self.work()
        self.delete(chat, with_knowledge=True)
        self.assertEqual("The robot moved to rack 9.", self.store.get(saved).text)

    def test_the_description_of_its_system_and_what_the_chat_added_to_other_memories_go_too(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the marmalade robot is in rack 7")
        memory = learned(self.store, chat, "The marmalade robot is in rack 7.", "marmalade robot is in rack 7")
        known = Memory(self.store, agent="codex").remember("The robot is in rack 7.", detect_project=False).record.id
        learned(self.store, chat, "The marmalade robot stands in rack 7.", "marmalade robot is in rack 7",
                outcome="already known", known=known)
        now = journal.utc_now()
        with self.store.transaction():
            self.store.connection.execute(
                "INSERT INTO systems(id,name,area,kind,summary,profiled,asset,asset_from,created_at,updated_at) VALUES"
                "('s-1','robot','x','y','The marmalade robot sits in rack 7.','f',?,'f',?,?)",
                (json.dumps({"fields": {"location": {"value": "marmalade rack 7", "cite": [memory]},
                                        "slots": {"value": "24", "cite": [known]}},
                             "notes": [{"value": "marmalade", "cite": [known, memory]}]}), now, now))
            self.store.set_note(memory, headline="marmalade robot", system_id="s-1", facet="", written_by="t", now=now)
        self.work()
        self.delete(chat, with_knowledge=True)
        self.assertNotIn("marmalade", "\n".join(self.store.connection.iterdump()).lower())
        self.assertEqual("The robot is in rack 7.", self.store.get(known).text)
        summary, profiled, asset, asset_from = self.store.connection.execute(
            "SELECT summary, profiled, asset, asset_from FROM systems").fetchone()
        self.assertEqual(("", None, None), (summary, profiled, asset_from))
        self.assertEqual({"fields": {"slots": {"value": "24", "cite": [known]}}, "notes": []}, json.loads(asset))

    def test_erasing_many_memories_reads_the_journal_once(self) -> None:
        memories = [Memory(self.store, agent="codex").remember(f"Fact number {n} about widget {n * 7}.",
                                                              detect_project=False).record.id for n in range(5)]
        for memory in memories:
            journal.record(self.store, "recall", "words of it", record_ids=[memory])
        seen = []
        self.store.connection.set_trace_callback(lambda sql: seen.append(sql) if "FROM events WHERE record_ids" in sql else None)
        self.store.erase(memories, now=journal.utc_now())
        self.assertEqual(1, len(seen))
        self.store.clear_erased()   # an erased memory's words are looked for once after it arrives, not every day
        seen.clear()
        self.store.clear_erased()
        self.assertEqual([], seen)
        for damaged in ("[]", "null", "{"):
            self.store.set_meta("erased.cleared", damaged)
            self.store.clear_erased()
        self.store.connection.set_trace_callback(None)
        self.assertNotIn("words of it", [row[0] for row in self.store.connection.execute("SELECT summary FROM events")])


class NothingLearnsFromItTests(KnowledgeCase):
    def learn(self, chat) -> object:
        extractor = mock.Mock(side_effect=AssertionError("no model may be asked"))
        return learn(logs=[chat.path], state=self.state, settings=LearnerSettings(enabled=True),
                     memory_factory=lambda: Memory(self.store, agent="learner"), extractor=extractor, dry_run=False,
                     right_away=True)

    def setUp(self) -> None:
        super().setUp()
        self.state = LearnerState(self.root / "state.json")

    def test_a_chat_the_user_asked_not_to_record_is_not_learned_even_with_history_off(self) -> None:
        conversation_settings.save(conversation_settings.ConversationSettings())
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 7")
        taken_back = learned(self.store, chat, "The robot is in rack 7.", "robot is in rack 7")
        kept = Memory(self.store, agent="codex").remember("Saved on purpose.", detect_project=False,
                                                         session=chat.session).record.id
        chat.user("This chat does not get recorded in the project")
        self.assertEqual(1, self.learn(chat).not_recorded)
        self.assertEqual("retired", self.store.get(taken_back).status)
        self.assertEqual("active", self.store.get(kept).status)
        chat.user("and later on")
        self.assertEqual(1, self.learn(chat).not_recorded)

    def test_taking_back_spares_what_the_user_confirmed_and_brings_back_what_was_replaced(self) -> None:
        first, chat = ClaudeChat(self.root), ClaudeChat(self.root)
        first.user("the robot is in rack 6")
        chat.user("the robot is in rack 7 now, and has 24 slots")
        old = learned(self.store, first, "The robot is in rack 6.", "robot is in rack 6")
        new = learned(self.store, chat, "The robot is in rack 7 now.", "robot is in rack 7")
        confirmed = learned(self.store, chat, "The robot has 24 slots.", "24 slots")
        self.store.supersede(old, new, now=journal.utc_now(), reason="newer")
        Memory(self.store, agent="user").confirm(confirmed)
        chat.user("Don't record this chat.")
        with mock.patch.object(journal, "utc_now", return_value=at(chat.minute)):   # the chat's clock, as ``include`` below
            self.assertEqual(1, self.learn(chat).not_recorded)
        status = lambda: [self.store.get(memory).status for memory in (old, new, confirmed)]  # noqa: E731
        self.assertEqual(["active", "retired", "active"], status())
        said, = [event for event in self.store.events(limit=50) if event["outcome"] == "left out"]
        self.assertIn(f"include {chat.session}", said["summary"])
        self.assertEqual(1, conversation_delete.include(self.store, chat.session, now=at(chat.minute)))
        self.assertEqual(["superseded", "active", "active"], status())
        asked = mock.Mock(spec=["extract"], extract=mock.Mock(return_value=[]))
        for n in range(6):
            chat.user(f"The tape robot of room {n} gets a new power supply, number {n * 7}, please note it down.")
        self.state = LearnerState(self.root / "state.json")
        report = self.learn_with(chat, asked, quick=True)
        self.assertEqual(0, report.not_recorded)
        asked.extract.assert_called()
        chat.user("Now really: this is private.")
        chat.user("Don't record this chat.")
        with mock.patch.object(journal, "utc_now", return_value=at(chat.minute + 1)):
            self.assertEqual(1, self.learn(chat).not_recorded)
        chat.user("and some more of it, said much later, about the tape robot")
        self.assertEqual(1, self.learn(chat).not_recorded)

    def test_taking_back_is_tried_again_when_the_memory_file_was_busy(self) -> None:
        busy = sqlite3.OperationalError("database is locked")
        for way in ("history", "learning"):
            with self.subTest(way=way):
                chat = ClaudeChat(self.root)
                chat.user("the robot is in rack 6")
                memory = learned(self.store, chat, "The robot is in rack 6.", "robot is in rack 6")
                chat.user("Don't record this chat.")
                go = self.work if way == "history" else lambda: self.learn(chat)
                with mock.patch.object(Store, "forget_quotes", side_effect=busy):
                    go()
                self.assertEqual("active", self.store.get(memory).status)
                go()
                self.assertEqual("retired", self.store.get(memory).status)

    def test_the_agents_own_exclude_call_stops_learning_too(self) -> None:
        for make in (ClaudeChat, CodexChat):
            with self.subTest(agent=make.agent):
                chat = make(self.root)
                chat.user("the robot is in rack 6, and this one is just between us")
                if make is ClaudeChat:
                    chat.tool("mcp__knowitall2__conversations", {"action": "exclude"}, "This chat is left out")
                else:
                    chat.item({"type": "McpToolCall", "server": "knowitall2", "tool": "conversations",
                               "arguments": {"action": "exclude"}, "result": {"content": []}})
                self.assertEqual(1, self.learn_nothing(chat).not_recorded)

    def test_learning_waits_when_it_cannot_tell_whether_the_chat_was_deleted(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 7")
        self.work()
        self.delete(chat, with_knowledge=True)
        self._archive.close()
        self._archive = None
        with mock.patch.object(conversation_delete, "Archive", side_effect=sqlite3.OperationalError("database is locked")):
            report = self.learn_nothing(chat)
        self.assertEqual((1, 0), (report.deferred, report.not_recorded))
        self.assertEqual(1, self.learn_nothing(chat).not_recorded)

    def test_a_chat_deleted_while_the_model_reads_it_leaves_nothing(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 6 with many tapes inside, please note it down")
        chat.says("Noted, the robot is in rack 6.")
        self.work()

        def extract(dossier):
            self.delete(chat, with_knowledge=True)
            return [{"text": "The tape robot is in rack 6 of the room.", "kind": "fact", "scope": "global",
                     "subjects": ["robot"], "tags": [], "evidence": "the robot is in rack 6 with many tapes inside",
                     "relation": "new", "known_id": "", "source": "user", "confidence": "high", "durable": True}]

        report = self.learn_with(chat, mock.Mock(spec=["extract"], extract=extract), quick=True)
        self.assertEqual(1, report.not_recorded)
        self.assertEqual(0, self.store.connection.execute("SELECT count(*) FROM records").fetchone()[0])

    def test_what_was_learned_stays_when_only_the_conversation_is_deleted(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 7")
        memory = learned(self.store, chat, "The robot is in rack 7.", "robot is in rack 7")
        self.work()
        self.delete(chat, with_knowledge=False)
        chat.user("resumed later")
        self.assertEqual(1, self.learn(chat).not_recorded)
        self.work()
        self.assertEqual("active", self.store.get(memory).status)

    def test_a_deleted_chat_is_not_learned_again(self) -> None:
        chat = ClaudeChat(self.root)
        chat.user("the robot is in rack 7")
        self.work()
        self.delete(chat, with_knowledge=True)
        self.assertEqual(1, self.learn(chat).not_recorded)


class SharedDeletionTests(TwoComputers):
    """Deleting on one computer what a server shares with another."""

    def test_the_words_go_from_the_server_and_the_other_computer_and_waiting_is_shown_until_then(self) -> None:
        self.connect("a")
        self.connect("b", upload=False)
        with self.on("a") as store, mock.patch.dict(os.environ, {
                "CLAUDE_CONFIG_DIR": str(self.root / "claude"), "CODEX_HOME": str(self.root / "codex")}):
            conversation_settings.save(conversation_settings.turned_on(
                conversation_settings.load(), now=NOW - timedelta(hours=1)))
            chat = ClaudeChat(self.root)
            chat.user("the marmalade is in rack 7")
            memory = learned(store, chat, "The marmalade is in rack 7.", "marmalade is in rack 7")
            with Archive() as archive:
                conversation_work._pass(archive, store, seconds=60, now=NOW)
        self.sync("a")
        self.sync("b")
        with self.on("b") as store:
            self.assertIn("marmalade", store.get(memory).text)
        self.stop_server()
        with self.on("a") as store, Archive() as archive:
            conversation_delete.delete(archive, store, family(chat), chat.agent, chat.session, with_knowledge=True)
            self.assertEqual(1, conversation_delete.finish(archive, store))
            self.assertEqual(1, conversation_delete.pending(archive))
            self.assertTrue(conversation_settings.active())
        self.start_server()
        self.assertIsNone(self.sync("a").problem)
        with self.on("a") as store, Archive() as archive:
            self.assertEqual(0, conversation_delete.finish(archive, store))
            self.assertEqual(0, conversation_delete.pending(archive))
        with self.on("a"):   # each computer's report on itself replaces its last one every few minutes
            from knowitall2 import device

            self.assertTrue(device.send(connected.client_for(connected.load(), None, timeout=10), force=True))
        self.sync("b")
        with self.on("b") as store:
            self.assertEqual((ERASED_TEXT, "retired"), (store.get(memory).text, store.get(memory).status))
            store.clear_erased()
            self.assertNotIn("marmalade", "\n".join(store.connection.iterdump()))
        server = self.server.open()
        try:
            left = [line[:300] for line in server.connection.iterdump() if "marmalade" in line]
            self.assertEqual([], left)
        finally:
            server.close()

    def test_a_crossed_change_elsewhere_does_not_bring_the_words_back(self) -> None:
        self.connect("a")
        self.connect("b", upload=False)
        with self.on("a") as store:
            memory = self.remember(store, "The marmalade is in rack 7.")
        self.sync("a")
        self.sync("b")
        with self.on("a") as store, Archive() as archive:
            archive.note_erased([memory], NOW.isoformat(), "f")
            conversation_delete.finish(archive, store)
        with self.on("b") as store:   # changed there later, before it heard of the deletion
            store.set_tags(memory, ["later"], now="2099-01-01T00:00:00Z")
        self.sync("b")
        self.sync("a")
        with self.on("a") as store, Archive() as archive:
            conversation_delete.finish(archive, store)
            self.assertEqual(ERASED_TEXT, store.get(memory).text)
            self.assertEqual(1, conversation_delete.pending(archive))

    def test_a_change_made_offline_and_sent_after_the_deletion_does_not_bring_the_words_back(self) -> None:
        self.connect("a")
        self.connect("b", upload=False)
        with self.on("a") as store:
            memory = self.remember(store, "The marmalade is in rack 7.")
        self.sync("a")
        self.sync("b")
        with self.on("b") as store:
            store.set_tags(memory, ["later"], now="2099-01-01T00:00:00Z")
        with self.on("a") as store, Archive() as archive:
            archive.note_erased([memory], NOW.isoformat(), "f")
            conversation_delete.finish(archive, store)
        self.sync("a")
        with self.on("a") as store, Archive() as archive:
            self.assertEqual(0, conversation_delete.finish(archive, store))   # the server has it
        self.sync("b")
        self.sync("a")
        with self.on("a") as store, Archive() as archive:
            conversation_delete.finish(archive, store)
            self.assertEqual(ERASED_TEXT, store.get(memory).text)
            self.assertEqual(1, conversation_delete.pending(archive))
        for name in ("a", "b"):
            self.sync(name)
        with self.on("b") as store:
            self.assertEqual(ERASED_TEXT, store.get(memory).text)


if __name__ == "__main__":
    unittest.main()
