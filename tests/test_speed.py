"""What keeps answers quick on a large store: the lookups made at every session start and message follow an index,
and how long answers take is kept."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _support import make_repository
from knowitall2 import chats, commands
from knowitall2.memory import Memory
from knowitall2.sources import evidence
from knowitall2.store import Store


def plan(store: Store, run, *, containing: str = "") -> str:
    """Explain the last matching statement. FTS5 can trace its own reads after the query."""

    asked: list[str] = []
    store.connection.set_trace_callback(asked.append)
    try:
        run()
    finally:
        store.connection.set_trace_callback(None)
    sql = next(query for query in reversed(asked) if containing in query)
    return " | ".join(row[3] for row in store.connection.execute("EXPLAIN QUERY PLAN " + sql))


class LookupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = Store.in_memory()
        self.addCleanup(self.store.close)
        self.memory = Memory(self.store, agent="codex")

    def test_the_chats_of_a_memory_are_found_by_index(self) -> None:
        for run in (lambda: self.store.said_in_sessions("k-1"),
                    lambda: commands.folded_sessions(self.store.connection, ["k-1", "k-2"])):
            self.assertIn("records_by_successor (superseded_by=? AND status=?)", plan(self.store, run))

    def test_the_memories_of_a_chat_are_found_by_index(self) -> None:
        self.assertIn("records_by_session (source_session=? AND status=?)",
                      plan(self.store, lambda: self.store.from_session("chat-1", limit=5)))

    def test_full_text_search_starts_with_matches_even_when_project_sizes_differ(self) -> None:
        db = self.store.connection
        now = "2026-12-30T00:00:00Z"
        db.executemany("INSERT INTO projects (id, name, created_at, last_seen_at) VALUES (?, ?, ?, ?)",
                       [(str(i), f"Project {i}", now, now) for i in range(257)])

        def add(i: int, project: int, text: str = "router") -> None:
            self.store.insert_record(
                record_id=f"k-{i}", kind="fact", text=f"{text} {i}",
                subjects=[], tags=[], scope="project", project_id=str(project), verification="observed",
                source_kind="observed", source_agent=None, content_hash=str(i), now=now)

        def check(statistics: str) -> None:
            match = '"print"*'
            for label, run in (
                ("all counts", lambda: self.store.count_matching(match, project_id=None, scope="everywhere")),
                ("project counts", lambda: self.store.count_matching(match, project_id="0", scope="project")),
                ("ranking", lambda: self.store.search(match, project_id="0", scope="project", limit=8)),
                ("context", lambda: self.store.context_candidates(match, project_ids=["0"], limit=8)),
            ):
                with self.subTest(statistics=statistics, query=label):
                    steps = plan(self.store, run, containing="records_fts MATCH")
                    # SQLite can seek by rowid through the primary key or a covering index.
                    self.assertRegex(steps, r"records_fts VIRTUAL TABLE.*SEARCH r [^|]*rowid=")

        add(0, 0, "printer driver network setup")
        add(1, 1, "printer")
        add(2, 0, "printer printer")
        for i in range(3, 8):
            add(i, i)
        check("absent")
        db.execute("ANALYZE records")
        # The largest project grows while hundreds of others have just one record each.
        with self.store.transaction():
            for i in range(8, 1281):
                add(i, i if i <= 256 else 0)
        check("stale")
        db.execute("ANALYZE records")
        check("fresh")
        match = '"print"*'
        self.assertEqual(3, self.store.count_matching(match, project_id=None, scope="everywhere"))
        self.assertEqual(2, self.store.count_matching(match, project_id="0", scope="project"))
        ranked = self.store.search(match, project_id="0", scope="project", limit=8)
        context = self.store.context_candidates(match, project_ids=["0"], limit=8)
        for results in (ranked, context):
            self.assertEqual(["k-2", "k-0"], [row.id for row, _ in results])

        # A search of other projects stays FTS-first even when this project shrinks.
        add(1281, 1, "printer")

        def small():
            return self.store.search(match, project_id="1", scope="project", limit=8)

        def count_small():
            return self.store.count_matching(match, project_id="1", scope="project")

        def others():
            return self.store.search(match, project_id="1", scope="project", limit=8, other_projects=True)

        self.assertEqual(2, len(small()))
        self.assertRegex(plan(self.store, small, containing="records_fts MATCH"), r"records_fts VIRTUAL TABLE.*SEARCH r ")
        self.store.retire("k-1281", reason=None, now=now)
        for run in (small, count_small):
            steps = plan(self.store, run, containing="records_fts MATCH")
            self.assertRegex(steps, r"SEARCH r .*records_fts VIRTUAL TABLE")
        self.assertRegex(plan(self.store, others, containing="records_fts MATCH"), r"records_fts VIRTUAL TABLE.*SEARCH r ")
        self.assertEqual(["k-1"], [row.id for row, _ in small()])
        self.assertEqual(["k-2", "k-0"], [row.id for row, _ in others()])
        self.assertEqual(1, count_small())
        self.assertEqual([], self.store.search(match, project_id="2", scope="project", limit=8))
        self.assertEqual([], self.store.search(match, project_id=None, scope="project", limit=8))
        self.assertEqual(0, self.store.count_matching(match, project_id=None, scope="project"))

    def test_a_store_made_before_gains_the_indexes_when_opened(self) -> None:
        path = Path(self.temporary.name) / "knowitall2.db"
        store = Store.open(path)
        names = ("records_by_successor", "records_by_session")
        for name in names:
            store.connection.execute(f"DROP INDEX {name}")
        store.close()
        store = Store.open(path)
        self.addCleanup(store.close)
        self.assertEqual(set(names), {row[0] for row in store.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name IN (?, ?)", names)})

    def test_a_stored_project_is_read_without_counting_every_projects_memories(self) -> None:
        folder = make_repository(Path(self.temporary.name) / "alpha", "https://gitlab.example.com/team/alpha.git")
        self.memory.remember("The build runs on Node 22.", project_path=folder)
        known = self.memory.project_for(folder)
        with mock.patch.object(self.store, "project_list", side_effect=AssertionError("counted")):
            found = self.memory.stored_project(known.id)
            self.assertIsNone(self.memory.stored_project("prj-none"))
        self.assertEqual((known.id, known.name, known.remote), (found.id, found.name, found.remote))

    def test_no_pattern_is_built_for_a_folder_the_calls_do_not_name(self) -> None:
        root = Path(self.temporary.name).resolve()
        known = [(f"prj-{name}", name, str(root / name)) for name in ("alpha", "beta", "gamma")]
        with mock.patch.object(chats, "_folder_pattern", side_effect=chats._folder_pattern) as built:
            self.assertEqual({}, chats.projects_worked_in([], known))
            self.assertEqual({}, chats.projects_worked_in(["git status"], known))
            self.assertEqual(0, built.call_count)
            self.assertEqual({"prj-beta": 1}, chats.projects_worked_in([f"type {root / 'beta' / 'x.txt'}"], known))


    @unittest.skipUnless(os.name == "nt", "short names are Windows'")
    def test_a_folder_named_by_its_short_name_is_still_found(self) -> None:
        known = [("prj-long", "long", r"C:\Users\John Smith\work"), ("prj-other", "other", r"C:\Other")]
        short = {known[0][2]: r"C:\Users\JOHNSM~1\work"}
        with mock.patch.object(chats, "short_path", side_effect=short.get):
            for written in (r"type C:\Users\JOHNSM~1\work\a.txt", "cat /c/Users/johnsm~1/work/a.txt"):
                with self.subTest(written):
                    self.assertEqual({"prj-long": 1}, chats.projects_worked_in([written], known))


class AnswerTimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = make_repository(Path(self.temporary.name) / "alpha", "https://gitlab.example.com/team/alpha.git")
        self.store = Store.in_memory()
        self.addCleanup(self.store.close)
        self.memory = Memory(self.store, agent="codex")

    def details(self, kind: str) -> list[dict]:
        return [json.loads(row[0]) for row in self.store.connection.execute(
            "SELECT details FROM events WHERE kind = ? ORDER BY seq", (kind,))]

    def test_a_search_keeps_its_time_scope_and_limit_and_a_briefing_its_time(self) -> None:
        saved = self.memory.remember("The router runs OpenWrt.", project_path=self.project).record
        self.memory.recall("router", project_path=self.project, limit=3, scope="project")
        self.memory.recall(saved.id, project_path=self.project)
        self.memory.briefing(project_path=self.project)
        self.memory.briefing(project_path=self.temporary.name)
        named, by_id = self.details("recall")
        self.assertEqual(("project", 3), (named["scope"], named["limit"]))
        self.assertEqual(("all", 8), (by_id["scope"], by_id["limit"]))
        for kept in [named, by_id, *self.details("briefing")]:
            self.assertIsInstance(kept["ms"], int)
        times = self.store.answer_times(since="2000-01-01T00:00:00Z")
        self.assertEqual((2, 2), (len(times["recall"]), len(times["briefing"])))

    def test_times_are_sorted_and_entries_without_one_are_left_out(self) -> None:
        for at, kind, details in (("2026-12-20T00:00:00Z", "recall", {"ms": 900}),
                                  ("2026-12-21T00:00:00Z", "recall", {"ms": 40}),
                                  ("2026-12-21T00:00:00Z", "recall", {}),
                                  ("2026-12-21T00:00:00Z", "briefing", {"ms": "soon"}),
                                  ("2026-12-01T00:00:00Z", "recall", {"ms": 5}),
                                  ("2026-12-21T00:00:00Z", "learning", {"ms": 7})):
            self.store.add_event(at=at, kind=kind, summary="x", details=details)
        self.assertEqual({"recall": [40, 900]}, self.store.answer_times(since="2026-12-15T00:00:00Z"))


class RepeatedReadingTests(unittest.TestCase):
    def test_a_name_or_address_is_worked_out_once_however_often_it_is_asked_for(self) -> None:
        evidence._address.cache_clear()
        evidence._name.cache_clear()
        with mock.patch.object(evidence, "ip_address", wraps=evidence.ip_address) as parsed:
            for _ in range(50):
                self.assertEqual("host-1.example.test", evidence.name("Host-1.example.test."))
                self.assertEqual("10.0.0.5", evidence.address("10.0.0.5/24"))
                self.assertIsNone(evidence.name("10.0.0.5"))
                self.assertIsNone(evidence.address(None))
        self.assertLessEqual(parsed.call_count, 4)


if __name__ == "__main__":
    unittest.main()
