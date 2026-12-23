"""Where, how often and to how many chats an optional request to an agent is shown.

From 2026-12-16 to 2026-12-22 five machine and placement checks were shown 539 times, in every briefing and under
every search; none was answered after its 25th showing, and a new one was shown 30 times in its first five hours.
"""

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest import mock

from _support import Clock, make_repository

from test_sync_traps import ConnectedPair

from knowitall2 import hooks, review
from knowitall2.memory import Memory
from knowitall2.paths import database_path
from knowitall2.store import Store

START = "2026-12-23T08:00:00Z"
ASKS = "KnowItAll2 asks"
PROMPT = "KnowItAll2 shows these as one machine because their names match: web and web2."


def later(value: str, **much) -> str:
    return (review._parse(value) + timedelta(**much)).strftime("%Y-%m-%dT%H:%M:%SZ")


def ask(store: Store, task_id: str = "t-machine1", *, kind: str = "same_machine", system_id: str | None = None,
        now: str = START) -> str:
    store.add_task(task_id=task_id, kind=kind, system_id=system_id, facet=f"f|{task_id}", prompt=PROMPT, now=now)
    return task_id


class RequestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = make_repository(Path(self.temporary.name) / "alpha", "https://gitlab.example.com/team/alpha.git")
        self.store = Store.in_memory()
        self.addCleanup(self.store.close)
        self.clock = Clock(START)
        self.memory = Memory(self.store, agent="codex", clock=self.clock)

    def briefing(self) -> str:
        return self.memory.briefing(project_path=self.project)

    def rest(self) -> None:
        self.clock.value = later(self.clock.value, seconds=review.REQUEST_REST.total_seconds())

    def web_server(self) -> None:
        """A known system, and a memory about it that a search for "web server port" finds."""

        self.store.upsert_system(system_id="sys-web", name="web", area="Other", kind="server", aliases=[],
                                 now=self.clock())
        record = self.memory.remember("The web server answers on port 8443.", project_path=self.project,
                                      source="observed").record
        self.store.set_note(record.id, headline="Web server port", system_id="sys-web", facet="about",
                            written_by="test", now=self.clock())

    def search(self) -> str:
        return self.memory.recall("web server port", project_path=self.project)


class WhereShownTests(RequestCase):
    def test_a_search_carries_no_request_about_something_it_did_not_find(self) -> None:
        self.web_server()
        for task_id, kind, system_id in (("t-machine1", "same_machine", None), ("t-runs1", "runs_on", "sys-other")):
            ask(self.store, task_id, kind=kind, system_id=system_id)
        found = self.search()
        self.assertIn("8443", found)
        self.assertNotIn(ASKS, found)
        self.assertEqual([0, 0], [task["offered"] for task in self.store.tasks()])
        self.assertIn(ASKS, self.briefing())   # nothing closer to the work waits there

    def test_a_search_that_finds_the_machine_carries_its_check(self) -> None:
        self.web_server()
        task = ask(self.store, system_id="sys-web")
        self.assertIn(task, self.search())
        self.assertEqual(1, self.store.task(task)["offered"])

    def test_a_check_that_fits_any_chat_is_shown_only_so_many_times(self) -> None:
        self.web_server()
        task = ask(self.store, system_id="sys-web")
        for _ in range(review.BROAD_OFFERS):
            self.assertIn(task, self.briefing())
            self.rest()
        self.assertNotIn(ASKS, self.briefing())
        self.assertEqual(review.BROAD_OFFERS, self.store.task(task)["offered"])
        self.assertEqual("open", self.store.task(task)["status"])   # it ends by an answer or by age, as before
        self.assertIn(task, self.search())   # a chat that looks at its machine still sees it


    def test_a_check_is_found_by_either_of_its_two_systems(self) -> None:
        self.web_server()
        self.store.add_task(task_id="t-pair", kind="same_machine", system_id="sys-first", facet="f1|sys-first|sys-web",
                            prompt=PROMPT, now=START)
        self.assertIn("t-pair", self.search())

    def test_a_search_offers_what_it_found_with_only_some_of_the_keywords(self) -> None:
        self.web_server()
        task = ask(self.store, system_id="sys-web")
        found = self.memory.recall("web server port kubernetes ingress", project_path=self.project)
        self.assertIn("Partial matches", found)
        self.assertIn(task, found)

    def test_a_request_close_to_the_work_that_rests_still_holds_back_the_others(self) -> None:
        project = self.memory.project_for(self.project).id
        self.store.add_task(task_id="t-near", kind="find_out", project_id=project, prompt="Where is it?", now=START)
        ask(self.store, "t-broad")
        self.assertIn("t-near", self.briefing())
        self.assertNotIn(ASKS, self.briefing())
        self.assertEqual(0, self.store.task("t-broad")["offered"])

    def test_checks_shown_their_share_of_times_keep_no_new_one_from_being_asked(self) -> None:
        from knowitall2.sources import checks, placement, resolve

        pairs = [f"f{n}|a{n}|b{n}" for n in range(checks.MAX_OPEN + 1)]
        view = mock.Mock(checks=[{"verify": False, "facet": pair} for pair in pairs])
        with mock.patch.object(resolve, "view", return_value=view), \
                mock.patch.object(checks, "_facet", side_effect=lambda check: check["facet"]), \
                mock.patch.object(placement, "candidates", return_value=pairs), \
                mock.patch.object(placement, "_facet", side_effect=lambda pair: pair), \
                mock.patch.object(review, "ask_identity") as identity, \
                mock.patch.object(review, "ask_placement") as placed:
            for module, asked, kind in ((checks, identity, checks.KIND), (placement, placed, placement.KIND)):
                for number in range(module.MAX_OPEN):
                    self.store.add_task(task_id=f"t-{kind}{number}", kind=kind, facet=pairs[number], prompt=PROMPT,
                                        now=START)
                module.keep_up(self.memory)
                asked.assert_not_called()   # as many are being shown as may be
                self.store.connection.execute("UPDATE agent_tasks SET offered = ? WHERE id = ?",
                                              (review.BROAD_OFFERS, f"t-{kind}0"))
                module.keep_up(self.memory)
                asked.assert_called_once()
                self.assertEqual(pairs[module.MAX_OPEN], asked.call_args.args[2])


class RestTests(RequestCase):
    def test_a_request_just_shown_rests_before_it_is_shown_again(self) -> None:
        task = ask(self.store)
        self.assertIn(task, self.briefing())
        self.clock.value = later(START, seconds=review.REQUEST_REST.total_seconds() - 1)
        self.assertNotIn(ASKS, self.briefing())
        self.assertEqual(1, self.store.task(task)["offered"])
        self.clock.value = later(self.clock.value, seconds=1)
        self.assertIn(task, self.briefing())

    def test_a_check_about_what_a_chat_keeps_searching_rests_too(self) -> None:
        self.web_server()
        task = ask(self.store, system_id="sys-web")
        self.assertEqual([True, False, False], [task in self.search() for _ in range(3)])
        self.rest()
        self.assertIn(task, self.search())

    def test_a_new_request_is_shown_at_once(self) -> None:
        self.assertIn(ask(self.store), self.briefing())

    def test_requests_take_turns(self) -> None:
        both = {ask(self.store, "t-one"), ask(self.store, "t-two")}
        briefings = [self.briefing() for _ in range(3)]
        shown = [{task for task in both if task in text} for text in briefings]
        self.assertEqual(both, shown[0] | shown[1])
        self.assertEqual([1, 1, 0], [len(tasks) for tasks in shown])

    def test_one_an_agent_could_not_tell_rests_as_well(self) -> None:
        task = ask(self.store)
        self.briefing()
        self.rest()
        self.store.update_task(task, now=self.clock(), result="codex could not tell: no access")
        self.assertNotIn(ASKS, self.briefing())

    def test_every_kind_of_request_rests(self) -> None:
        project = self.memory.project_for(self.project).id
        self.store.add_task(task_id="t-near", kind="find_out", project_id=project, prompt="Where is it?", now=START)
        self.assertEqual([True, False], ["t-near" in self.briefing() for _ in range(2)])
        self.store.update_task("t-near", status="done", now=START)
        older = self.memory.remember("The CI runner is ci01.", project_path=self.project, source="observed").record
        newer = self.memory.remember("The CI runner is ci02.", project_path=self.project).record
        self.assertTrue(review.ask_conflict(self.memory, older, newer))
        [question] = self.store.open_questions(limit=5)
        check = review.start_check(self.memory, question, [older, newer], plain=None, labels=None, reason=None)
        self.assertEqual([True, False], [check in self.briefing() for _ in range(2)])
        # Tried just before its rest was over, and not settled: it rests again.
        self.clock.value = later(self.clock.value, seconds=review.REQUEST_REST.total_seconds() - 60)
        said = review.settle_task(self.memory, check, choice="use_new", found="no access", certain=False)
        self.assertIn("stays open", said)
        self.clock.value = later(self.clock.value, seconds=60)
        self.assertNotIn(ASKS, self.briefing())

    def test_a_time_far_ahead_from_a_computer_with_a_wrong_clock_does_not_silence_a_request(self) -> None:
        task = ask(self.store)
        self.assertTrue(self.store.offer_task(self.store.task(task), now="2031-01-01T00:00:00Z"))
        self.assertIn(task, self.briefing())


class OneStepTests(RequestCase):
    """Choosing a request and counting it is one step: what is not counted is not shown."""

    def setUp(self) -> None:
        super().setUp()
        self.home = Path(self.temporary.name) / "home"
        patched = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.home)})
        patched.start()
        self.addCleanup(patched.stop)
        with self.open() as store:
            Memory(store, agent="codex", clock=self.clock).remember("The build server is build01.", scope="project",
                                                                     project_path=self.project)
            self.task = ask(store, now=later(START, days=-1))

    def open(self, **options):
        return closing(Store.open(database_path(), **options))

    def offered(self) -> int:
        with self.open() as store:
            return store.task(self.task)["offered"]

    def start_chat(self) -> str:
        output = hooks.session_start(json.dumps({"cwd": str(self.project), "source": "startup"}),
                                     start_learner=lambda: None)
        return json.loads(output)["hookSpecificOutput"]["additionalContext"]

    def together(self, act, count: int = 8) -> list[str]:
        ready, results, problems = threading.Barrier(count), [], []

        def run() -> None:
            try:
                ready.wait()
                results.append(act())
            except Exception as exc:   # shown by the test, not lost in the thread
                problems.append(exc)

        threads = [threading.Thread(target=run) for _ in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([], problems)
        self.assertEqual(count, len(results))
        return results

    def test_of_chats_that_ask_together_one_is_shown_the_request(self) -> None:
        def act() -> str:
            with self.open(timeout=30) as store:
                return Memory(store, agent="codex", clock=self.clock).briefing(project_path=self.project)

        self.assertEqual(1, sum(ASKS in text for text in self.together(act)))
        self.assertEqual(1, self.offered())

    def test_of_chats_that_start_together_one_is_shown_the_request(self) -> None:
        with mock.patch.object(hooks, "WRITE_TIMEOUT_SECONDS", 30):
            briefings = self.together(self.start_chat)
        self.assertTrue(all("build01" in text for text in briefings))
        self.assertEqual(1, sum(ASKS in text for text in briefings))
        self.assertEqual(1, self.offered())

    def test_a_chat_starting_while_the_store_is_busy_gets_its_briefing_without_a_request(self) -> None:
        busy = sqlite3.connect(database_path(), isolation_level=None)
        self.addCleanup(busy.close)
        busy.execute("BEGIN IMMEDIATE")
        with mock.patch.object(hooks, "WRITE_TIMEOUT_SECONDS", 0.05):
            briefing = self.start_chat()
        busy.execute("ROLLBACK")
        self.assertIn("build01", briefing)
        self.assertNotIn(ASKS, briefing)
        self.assertNotIn(self.task, briefing)
        self.assertEqual(0, self.offered())
        self.assertIn("save durable facts with remember", briefing.splitlines()[-1])
        self.assertIn(self.task, self.start_chat())   # it was not used up

    def test_a_chat_whose_showing_cannot_be_counted_is_shown_no_request(self) -> None:
        with self.open() as store:
            memory = Memory(store, agent="codex", clock=self.clock)
            with mock.patch.object(Store, "offer_task", side_effect=sqlite3.OperationalError("database is locked")):
                briefing = memory.briefing(project_path=self.project)
        self.assertIn("build01", briefing)
        self.assertNotIn(ASKS, briefing)
        self.assertEqual(0, self.offered())

    def put_off(self, fail) -> tuple[str, int]:
        """A briefing read on a store opened only to read, and its writes made with ``fail`` (memory, store) in
        the way: what is shown, and how often it was counted."""

        with closing(Store.open_read_only(database_path())) as reader:
            memory = Memory(reader, agent="codex", clock=self.clock)
            memory.put_off_writes()
            text = memory.briefing(project_path=self.project)
        self.assertIn(ASKS, text)
        with self.open() as store:
            fail(memory, store)
            with self.assertRaises(sqlite3.OperationalError):
                memory.make_writes(store)
        text = memory.only_counted(text)
        self.assertIn("build01", text)
        return text, self.offered()

    def test_a_request_whose_showing_does_not_commit_is_not_shown(self) -> None:
        def at_commit(memory: Memory, store: Store) -> None:
            store.before_commit = mock.Mock(side_effect=sqlite3.OperationalError("disk is full"))

        text, offered = self.put_off(at_commit)
        self.assertNotIn(ASKS, text)
        self.assertEqual(0, offered)

    def test_a_request_that_was_counted_is_shown_though_a_later_write_fails(self) -> None:
        def after(memory: Memory, store: Store) -> None:
            memory._write(mock.Mock(side_effect=sqlite3.OperationalError("disk is full")), alone=True)

        text, offered = self.put_off(after)
        self.assertIn(self.task, text)
        self.assertEqual(1, offered)

    def test_an_ended_request_is_never_counted(self) -> None:
        with self.open() as store:
            store.update_task(self.task, status="done", now=START)
            self.assertFalse(store.offer_task(store.task(self.task), now=START))

    def test_the_request_is_chosen_again_inside_the_write(self) -> None:
        """What another chat did between the first look and the write lock is seen: the next one is shown."""

        with self.open() as store:
            ask(store, "t-second")
            begin = store.transaction

            def other_chat_first():
                with self.open() as other:
                    self.assertTrue(other.offer_task(other.task(self.task), now=START))
                return begin()

            with mock.patch.object(store, "transaction", side_effect=other_chat_first):
                shown = review.offer_tasks(store, project_id=None, now=START)
        self.assertEqual(["t-second"], [task["id"] for task in shown])

    def test_a_request_settled_while_the_briefing_was_read_is_not_shown(self) -> None:
        opened = Store.open

        def settled_first(path, **options):
            store = opened(path, **options)
            store.update_task(self.task, status="done", now=START)
            return store

        with mock.patch.object(Store, "open", side_effect=settled_first):
            briefing = self.start_chat()
        self.assertIn("build01", briefing)
        self.assertNotIn(ASKS, briefing)
        with self.open() as store:
            self.assertEqual(("done", 0), (store.task(self.task)["status"], store.task(self.task)["offered"]))


class TwoComputersTests(ConnectedPair):
    def setUp(self) -> None:
        super().setUp()
        with self.on("a") as store:
            self.task = ask(store, now="2026-10-01T10:00:00Z")
        self.sync("a")
        self.sync("b")

    def offer(self, computer: str, now: str) -> list[str]:
        with self.on(computer) as store:
            return [task["id"] for task in review.offer_tasks(store, project_id=None, now=now)]

    def settle(self, computer: str, now: str, status: str | None = "done", result: str | None = "as-1") -> None:
        with self.on(computer) as store:
            store.update_task(self.task, status=status, result=result, now=now)

    def everywhere(self) -> list[tuple[str, str]]:
        for _ in range(2):
            for computer in "ab":
                self.assertIsNone(self.sync(computer).problem)
        found = [self.server_row("agent_tasks", self.task)]
        for computer in "ab":
            with self.on(computer) as store:
                found.append(store.task(self.task))
        return [(row["status"], row["result"]) for row in found]

    def test_a_request_shown_on_one_computer_rests_on_the_other(self) -> None:
        self.assertEqual([self.task], self.offer("a", "2026-10-01T11:00:00Z"))
        self.sync("a")
        self.sync("b")
        self.assertEqual([], self.offer("b", "2026-10-01T11:30:00Z"))
        self.assertEqual([self.task], self.offer("b", later("2026-10-01T11:00:00Z",
                                                             seconds=review.REQUEST_REST.total_seconds())))

    def test_an_answer_is_not_undone_by_a_later_showing_elsewhere(self) -> None:
        self.settle("a", "2026-10-01T11:00:00Z")
        self.sync("a")
        self.assertEqual([self.task], self.offer("b", "2026-10-01T11:01:00Z"))   # b has not heard of the answer
        self.assertEqual([("done", "as-1")] * 3, self.everywhere())

    def test_an_answer_that_arrives_after_a_later_showing_still_counts(self) -> None:
        self.settle("a", "2026-10-01T11:00:00Z")
        self.assertEqual([self.task], self.offer("b", "2026-10-01T11:01:00Z"))
        self.sync("b")
        self.assertEqual([("done", "as-1")] * 3, self.everywhere())

    def test_a_request_that_ended_any_way_stays_ended(self) -> None:
        for status in ("given_up", "unresolved", "escalated"):
            for first, second in ("ab", "ba"):
                with self.subTest(status=status, first=first):
                    with self.on("a") as store:
                        self.task = ask(store, f"t-{status}-{first}", now="2026-10-01T10:00:00Z")
                    self.sync("a")
                    self.sync("b")
                    self.settle("a", "2026-10-01T11:00:00Z", status=status, result=None)
                    with self.on("b") as store:
                        self.assertTrue(store.offer_task(store.task(self.task), now="2026-10-01T11:01:00Z"))
                    self.sync(first)
                    self.sync(second)
                    self.assertEqual([(status, None)] * 3, self.everywhere())

    def test_an_answer_wins_over_an_end_that_found_nothing(self) -> None:
        for number, (status, result) in enumerate((("given_up", None), ("done", "no longer needed"))):
            for first, second in ("ab", "ba"):
                with self.subTest(status=status, first=first):
                    with self.on("a") as store:
                        self.task = ask(store, f"t-{number}-{first}", now="2026-10-01T10:00:00Z")
                    self.sync("a")
                    self.sync("b")
                    self.settle("a", "2026-10-01T11:00:00Z")
                    self.settle("b", "2026-10-01T11:05:00Z", status=status, result=result)
                    self.sync(first)
                    self.sync(second)
                    self.assertEqual([("done", "as-1")] * 3, self.everywhere())

    def test_showings_and_a_report_from_two_computers_are_both_kept(self) -> None:
        for first, second in ("ab", "ba"):
            with self.subTest(first=first):
                with self.on("a") as store:
                    self.task = ask(store, f"t-both-{first}", now="2026-10-01T10:00:00Z")
                self.sync("a")
                self.sync("b")
                with self.on("a") as store:
                    for minute in range(20):
                        self.assertTrue(store.offer_task(store.task(self.task), now=f"2026-10-01T10:{minute + 10}:00Z"))
                self.settle("a", "2026-10-01T11:00:00Z", status=None, result="codex could not tell: no access")
                with self.on("b") as store:
                    self.assertTrue(store.offer_task(store.task(self.task), now="2026-10-01T11:01:00Z"))
                self.sync(first)
                self.sync(second)
                self.assertEqual([("open", "codex could not tell: no access")] * 3, self.everywhere())
                for computer in "ab":
                    with self.on(computer) as store:
                        self.assertEqual((20, "2026-10-01T11:01:00Z"),
                                         (store.task(self.task)["offered"], store.task(self.task)["updated_at"]))

    def test_a_note_is_kept_when_another_computer_gives_the_request_up(self) -> None:
        note = "codex could not tell: no access"
        self.settle("a", "2026-10-01T11:00:00Z", status=None, result=note)
        self.settle("b", "2026-10-01T11:05:00Z", status="given_up", result=None)
        self.assertEqual([("given_up", note)] * 3, self.everywhere())

    def test_a_showing_by_a_computer_whose_clock_is_ahead_ends_no_rest_and_undoes_no_change(self) -> None:
        self.settle("a", "2026-10-01T10:30:00Z")   # the only other request
        self.everywhere()
        for ahead in ("2031-01-01T00:00:00Z", "2026-10-08T11:00:00Z"):   # years, or a week
            with self.subTest(ahead=ahead):
                self.server.clock = lambda: "2026-10-01T11:00:00Z"
                with self.on("a") as store:
                    self.task = ask(store, f"t-{ahead[:4]}", now="2026-10-01T10:00:00Z")
                self.sync("a")
                self.sync("b")
                self.assertEqual([self.task], self.offer("a", ahead))
                self.everywhere()
                # Kept with the time it arrived (and the few minutes clocks may differ), so it rests everywhere.
                self.assertEqual("2026-10-01T11:05:00Z", self.server_row("agent_tasks", self.task)["updated_at"])
                self.assertEqual([], self.offer("a", "2026-10-01T11:10:00Z") + self.offer("b", "2026-10-01T11:10:00Z"))
                self.server.clock = lambda: "2026-10-01T11:02:00Z"
                with self.on("b") as store:   # a change made from that version, by a clock a little behind it
                    store.connection.execute("UPDATE agent_tasks SET prompt = 'Moved.', updated_at = ? WHERE id = ?",
                                             ("2026-10-01T11:02:00Z", self.task))
                self.everywhere()
                self.assertEqual("Moved.", self.server_row("agent_tasks", self.task)["prompt"])
                self.server.clock = lambda: "2026-10-01T18:00:00Z"
                self.assertEqual([self.task], self.offer("b", "2026-10-01T18:00:00Z"))
                self.everywhere()
                self.assertEqual([], self.offer("b", "2026-10-01T18:05:00Z") + self.offer("a", "2026-10-01T18:05:00Z"))
                self.settle("a", "2026-10-01T19:00:00Z")
                self.everywhere()

    def test_a_computer_put_back_from_an_older_copy_does_not_open_an_answered_request(self) -> None:
        with self.on("a") as store:
            older = store.task(self.task)
        self.settle("a", "2026-10-01T11:00:00Z")
        self.sync("a")
        with self.on("a") as store:   # its own older version, then a showing of it
            store.connection.execute("UPDATE agent_tasks SET status = ?, result = ?, offered = ?, updated_at = ? "
                                     "WHERE id = ?", (older["status"], older["result"], older["offered"],
                                                      older["updated_at"], self.task))
            self.assertTrue(store.offer_task(store.task(self.task), now="2026-10-01T12:00:00Z"))
        self.assertEqual([("done", "as-1")] * 3, self.everywhere())


if __name__ == "__main__":
    unittest.main()
