"""Computers connected to a KnowItAll2 server: connecting, syncing, working offline, and taking turns."""

import json
import os
import socket
import sqlite3
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from _support import Clock, make_repository

from knowitall2 import connected, journal, sync
from knowitall2.memory import Memory
from knowitall2.paths import database_path
from knowitall2.remote import RemoteClient, RemoteError
from knowitall2.server import accounts, exchange
from knowitall2.server.web import KnowItAll2Server
from knowitall2.store import Store

NOW = "2026-10-01T12:00:00Z"
# A memory whose project never arrives: a page holding it fails when it is saved.
ORPHAN = {"table": "records", "key": "r-orphan", "op": "upsert", "row": {
    "id": "r-orphan", "kind": "fact", "text": "The NAS is nas01.", "subjects": "[]", "tags": "[]",
    "scope": "project", "project_id": "prj-missing", "status": "active", "verification": "observed",
    "source_kind": "agent", "content_hash": "h-1", "created_at": NOW, "updated_at": NOW}}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class TwoComputers(unittest.TestCase):
    """A real server, and two computers, each with its own data home."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.plain = self.root / "plain"  # not a repository: memories go to the global scope
        self.plain.mkdir()
        self.port = free_port()
        self.address = f"http://127.0.0.1:{self.port}"
        self.start_server()

    def start_server(self) -> None:
        self.server = KnowItAll2Server(self.root / "server", port=self.port)
        self.thread = threading.Thread(target=self.server.serve, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self) -> None:
        self.server.stop()
        self.thread.join(timeout=5)

    def code(self, name: str) -> str:
        store = self.server.open()
        try:
            return accounts.new_join_code(store, name, now=self.server.clock())["code"]
        finally:
            store.close()

    @contextmanager
    def on(self, computer: str):
        """Act as one computer: its data home, and its database open."""

        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / computer)}):
            store = Store.open(database_path())
            try:
                yield store
            finally:
                store.close()

    def remember(self, store: Store, text: str, *, now: str = NOW) -> str:
        return Memory(store, agent="codex", clock=Clock(now)).remember(text, project_path=self.plain).record.id

    def recall(self, store: Store, query: str) -> str:
        return Memory(store, agent="codex").recall(query, project_path=self.plain)

    def connect(self, computer: str, agent: str = "codex", *, upload: bool = True) -> dict:
        with self.on(computer) as store:
            return connected.connect(store, self.address, agent, self.code(f"{computer} - {agent}"), upload=upload)

    def sync(self, computer: str) -> connected.SyncReport:
        with self.on(computer) as store:
            return connected.sync_now(store)

    def on_server(self, record_id: str) -> str | None:
        """A memory's status on the server, or None when the server does not have it."""

        store = self.server.open()
        try:
            row = sync.read_row(store.connection, sync.table_for("records"), record_id)
        finally:
            store.close()
        return row["status"] if row else None


class ConnectingTests(TwoComputers):
    def test_the_first_computer_starts_the_server_and_the_second_gets_its_memory(self) -> None:
        with self.on("a") as store:
            self.remember(store, "The build server is build-1.")
        first = self.connect("a")
        self.assertEqual((first["first"], first["uploaded"]), (True, 1))
        second = self.connect("b", upload=False)
        self.assertEqual(second["received"], 1)
        with self.on("b") as store:
            self.assertIn("build-1", self.recall(store, "build server"))

    def test_a_second_agent_on_a_computer_gets_its_own_key(self) -> None:
        self.connect("a", "codex")
        report = self.connect("a", "claude-code")
        self.assertFalse(report["first"])
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "a")}):
            found = connected.load()
            self.assertEqual(sorted(found.keys), ["claude-code", "codex"])
            self.assertNotEqual(found.keys["codex"], found.keys["claude-code"])
        store = self.server.open()
        try:
            self.assertEqual(len(accounts.connections(store)), 2)
        finally:
            store.close()

    def test_a_computer_cannot_join_a_second_server_without_disconnecting(self) -> None:
        self.connect("a")
        code = self.code("a - other")
        with self.on("a") as store:
            with self.assertRaises(connected.ConnectError):
                connected.connect(store, "http://127.0.0.1:1", "claude-code", code, upload=False)
        store = self.server.open()
        try:
            self.assertEqual(len(accounts.waiting_codes(store, now=self.server.clock())), 1)  # the code was not spent
        finally:
            store.close()

    def test_a_bad_address_or_code_is_a_plain_error(self) -> None:
        with self.on("a") as store:
            with self.assertRaises(connected.ConnectError):
                connected.connect(store, "kia.example.lan", "codex", "AAAA", upload=False)
            with self.assertRaises(connected.ConnectError) as raised:
                connected.connect(store, self.address, "codex", "AAAA-BBBB-CCCC-DDDD", upload=False)
        self.assertIn("join code", str(raised.exception))
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "a")}):
            self.assertFalse(connected.is_connected())

    def test_disconnecting_keeps_the_memory_and_stops_noting_changes(self) -> None:
        with self.on("a") as store:
            self.remember(store, "The build server is build-1.")
        self.connect("a")
        with self.on("a") as store:
            connected.disconnect(store)
            self.remember(store, "The test server is test-1.")
            self.assertFalse(sync.has_pending(store))
            self.assertIn("build-1", self.recall(store, "build server"))
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "a")}):
            self.assertIsNone(connected.load())

    def test_a_send_cut_short_while_connecting_carries_on_at_the_next_sync(self) -> None:
        with self.on("a") as store:
            record_ids = [self.remember(store, f"Fact number {number} about host-{number}.") for number in range(5)]
        pushes = []

        class CutShort(RemoteClient):
            def push(self, operations):
                pushes.append(len(operations))
                if len(pushes) == 2:
                    raise RemoteError("the KnowItAll2 server did not answer in time")
                return super().push(operations)

        with mock.patch.object(connected, "BATCH", 2), self.on("a") as store:
            report = connected.connect(store, self.address, "codex", self.code("a - codex"), upload=True,
                                       remote_factory=CutShort)
            self.assertIn("did not answer", report["problem"])
            self.assertTrue(sync.has_pending(store))
            self.assertIsNone(connected.sync_now(store).problem)
            self.assertFalse(sync.has_pending(store))
        self.assertEqual([self.on_server(record_id) for record_id in record_ids], ["active"] * 5)

    def test_a_change_made_while_disconnected_reaches_the_server_on_reconnecting(self) -> None:
        with self.on("a") as store:
            record_id = self.remember(store, "The build server is build-1.")
        self.connect("a")
        with self.on("a") as store:
            first_source = sync.source_id(store)
            connected.disconnect(store)
            Memory(store, agent="codex", clock=Clock("2026-10-01T13:00:00Z")).forget(record_id, reason="moved")
        report = self.connect("a")
        self.assertEqual((report.get("problem"), report["uploaded"]), (None, 1))
        self.assertEqual(self.on_server(record_id), "retired")
        with self.on("a") as store:
            self.assertEqual(store.get(record_id).status, "retired")
            self.assertFalse(sync.has_pending(store))
            self.assertNotEqual(sync.source_id(store), first_source)  # a new connection sends with a new id

    def test_reconnecting_and_sending_unchanged_memories_again_is_no_disagreement(self) -> None:
        with self.on("a") as store:
            record_id = self.remember(store, "The build server is build-1.")
        self.connect("a")
        with self.on("a") as store:
            connected.disconnect(store)
        server = self.server.open()
        try:
            latest = sync.latest_change(server)
        finally:
            server.close()
        report = self.connect("a")  # --send-memories: the whole memory again, under a new connection
        self.assertEqual((report.get("problem"), report["uploaded"]), (None, 1))
        server = self.server.open()
        try:
            self.assertEqual(server.connection.execute("SELECT COUNT(*) FROM server_conflicts").fetchone()[0], 0)
            self.assertEqual(sync.latest_change(server), latest)
        finally:
            server.close()
        self.assertEqual(self.on_server(record_id), "active")

    def test_two_agents_on_one_computer_take_turns_without_a_disagreement(self) -> None:
        self.connect("a", "codex")
        self.connect("a", "claude-code")
        with self.on("a") as store:
            record_id = self.remember(store, "The build server is build-1.")
            self.assertIsNone(connected.sync_now(store, agent="codex").problem)
            Memory(store, agent="codex", clock=Clock(NOW)).forget(record_id, reason="in the same second")
            self.assertIsNone(connected.sync_now(store, agent="claude-code").problem)
            self.assertEqual(store.get(record_id).status, "retired")
            self.assertFalse(sync.has_pending(store))
        self.assertEqual(self.on_server(record_id), "retired")
        server = self.server.open()
        try:
            self.assertEqual(server.connection.execute("SELECT COUNT(*) FROM server_conflicts").fetchone()[0], 0)
        finally:
            server.close()

    def test_a_server_that_does_not_say_the_change_number_still_works(self) -> None:
        class OlderServer(RemoteClient):  # as 0.8.4 and earlier answer
            def push(self, operations):
                answer = super().push(operations)
                for result in answer.get("results", []):
                    if result.get("result") == "applied":
                        result.pop("seq", None)
                return answer

        self.connect("a")
        with self.on("a") as store:
            record_id = self.remember(store, "The build server is build-1.")
            remote = OlderServer(self.address, key=connected.load().key_for(None)[1], agent="codex")
            self.assertEqual(connected.sync_now(store, remote=remote).sent, 1)
            # The post-push pull supplies the change number even when an older
            # server's push acknowledgement does not include it.
            self.assertIsNotNone(store.connection.execute("SELECT seq FROM sync_seen WHERE key = ?",
                                                          (record_id,)).fetchone())
            self.assertFalse(sync.has_pending(store))
        self.assertEqual(self.on_server(record_id), "active")

    def test_a_store_error_while_connecting_is_reported_and_the_next_sync_works(self) -> None:
        self.connect("a")
        with self.on("a") as store:
            record_id = self.remember(store, "The build server is build-1.")
        self.sync("a")
        apply_pulled = sync.apply_pulled

        def with_an_orphan(target, changes, **options):
            return apply_pulled(target, [*changes, ORPHAN], **options)

        with self.on("b") as store:
            with mock.patch.object(sync, "apply_pulled", side_effect=with_an_orphan):
                report = connected.connect(store, self.address, "codex", self.code("b - codex"), upload=False)
            self.assertIn("memory store", report["problem"])
            self.assertIn("FOREIGN KEY", report["problem"])
            self.assertFalse(store.connection.in_transaction)
            self.assertEqual(connected.sync_now(store).received, 1)
            self.assertEqual(store.get(record_id).status, "active")


class ReplacingTests(TwoComputers):
    def test_each_replacing_connect_keeps_its_own_backup(self) -> None:
        with self.on("b") as store:
            record_id = self.remember(store, "The build server is build-1.")
        backups = []
        for _ in range(2):
            with self.on("b") as store:
                report = connected.connect(store, self.address, "codex", self.code("b - codex"), upload=False,
                                           replace=True)
                backups.append(Path(report["backup"]))
                connected.disconnect(store)
        self.assertNotEqual(backups[0], backups[1])
        self.assertTrue(backups[1].is_file())
        first = sqlite3.connect(str(backups[0]))
        try:
            found = first.execute("SELECT status FROM records WHERE id = ?", (record_id,)).fetchone()
        finally:
            first.close()
        self.assertEqual(found, ("active",))

    def test_after_replacing_a_memory_saved_in_a_project_this_computer_had_still_goes(self) -> None:
        self.connect("a")
        project = make_repository(self.root / "web", "https://git.example.com/team/web.git")
        with self.on("b") as store:
            Memory(store, agent="codex", clock=Clock()).remember("The web app builds with make.", scope="project", project_path=project)
        with self.on("b") as store:
            report = connected.connect(store, self.address, "codex", self.code("b - codex"), upload=False, replace=True)
        with self.on("b") as store:
            record_id = Memory(store, agent="codex", clock=Clock()).remember(
                "The web app deploys with make deploy.", scope="project", project_path=project).record.id
            found = connected.sync_now(store)
            self.assertEqual((found.problem, found.refused), (None, 0))
            self.assertFalse(sync.has_pending(store))
        self.assertTrue(report["first"])
        server = self.server.open()
        try:
            row = server.connection.execute("SELECT scope, project_id FROM records WHERE id = ?", (record_id,)).fetchone()
            self.assertEqual(row[0], "project")
            self.assertIsNotNone(server.connection.execute("SELECT 1 FROM projects WHERE id = ?", (row[1],)).fetchone())
        finally:
            server.close()


class PagedPullTests(TwoComputers):
    def test_a_memory_fetched_a_page_before_its_project_waits_for_it(self) -> None:
        first = make_repository(self.root / "web", "https://github.com/Org/MyRepo.git")
        clone = make_repository(self.root / "clone", "git@github.com:org/myrepo.git")
        self.connect("a")
        with self.on("a") as store:
            memory = Memory(store, agent="codex", clock=Clock())
            record_ids = {memory.remember(text, scope="project", project_path=first).record.id
                          for text in ("MyRepo builds with make.", "MyRepo deploys with make deploy.")}
        self.sync("a")
        with self.on("a") as store:  # another clone renames the project, so its newest change comes after its memories
            Memory(store, agent="codex", clock=Clock("2026-09-28T00:00:00Z")).recall("make", project_path=clone)
        self.sync("a")
        server = self.server.open()
        try:
            self.assertEqual([item["table"] for item in sync.changes_since(server, 0)["changes"]],
                             ["records", "records", "projects"])
            latest = sync.latest_change(server)
        finally:
            server.close()
        with mock.patch.object(connected, "BATCH", 1):
            report = self.connect("b", upload=False)
        self.assertNotIn("problem", report)
        with self.on("b") as store:
            self.assertEqual({row[0] for row in store.connection.execute("SELECT id FROM records")}, record_ids)
            self.assertEqual(sync.cursor(store), latest)


class SyncingTests(TwoComputers):
    def setUp(self) -> None:
        super().setUp()
        self.connect("a")
        self.connect("b", upload=False)

    def test_an_offline_duplicate_promotion_is_visible_when_the_sync_returns(self) -> None:
        text = "Require explicit approval before deploying production changes."
        with self.on("a") as store:
            canonical = Memory(store, agent="codex", clock=Clock()).remember(
                text, kind="note", detect_project=False).record.id
        with self.on("b") as store:
            memory = Memory(store, agent="codex", clock=Clock())
            alias = memory.remember(text, kind="note", detect_project=False).record.id
            memory.remember(text, kind="rule", source="user", detect_project=False)
        self.sync("a")
        report = self.sync("b")
        self.assertIsNone(report.problem)
        with self.on("b") as store:
            self.assertEqual(("rule", "user_stated", "active"),
                             (store.get(canonical).kind, store.get(canonical).verification, store.get(canonical).status))
            self.assertEqual("superseded", store.get(alias).status)
            self.assertIn(canonical, Memory(store, agent="codex").briefing(project_path=self.plain))
            self.assertFalse(sync.has_pending(store))
        self.sync("a")
        with self.on("a") as store:
            self.assertEqual("rule", store.get(canonical).kind)
            self.assertEqual("superseded", store.get(alias).status)

    def test_a_memory_saved_on_one_computer_reaches_the_other(self) -> None:
        with self.on("a") as store:
            record_id = self.remember(store, "The build server is build-1.")
            self.assertEqual(store.get(record_id).source_computer is not None, True)
        self.assertEqual(self.sync("a").sent, 1)
        self.assertEqual(self.sync("b").received, 1)
        with self.on("b") as store:
            self.assertIn(record_id, self.recall(store, "build server"))

    def test_changes_wait_while_the_server_is_down(self) -> None:
        self.stop_server()
        with self.on("a") as store:
            self.remember(store, "The build server is build-1.")
            report = connected.sync_now(store)
            self.assertIn("cannot reach", report.problem)
            self.assertTrue(sync.has_pending(store))
            self.assertIn("build-1", self.recall(store, "build server"))
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "a")}):
            status = connected.read_status()
        self.assertTrue(status["unsent"])
        self.assertIn("cannot reach", status["problem"])
        self.start_server()
        self.assertEqual(self.sync("a").sent, 1)
        self.assertEqual(self.sync("b").received, 1)

    def test_a_change_made_after_restoring_an_older_copy_of_the_database_is_sent(self) -> None:
        older = self.root / "older.db"
        with self.on("a") as store:
            path = database_path()
            copy = sqlite3.connect(str(older))
            try:
                store.connection.backup(copy)
            finally:
                copy.close()
            self.remember(store, "The build server is build-1.")
        self.sync("a")
        source, target = sqlite3.connect(str(older)), sqlite3.connect(str(path))
        try:
            source.backup(target)  # the older copy reuses the change numbers the memory above was sent with
        finally:
            source.close()
            target.close()
        with self.on("a") as store:
            record_id = self.remember(store, "The test server is test-1.")
        self.assertEqual(self.sync("a").problem, None)
        self.assertEqual(self.on_server(record_id), "active")

    def test_memories_waiting_for_their_project_do_not_hold_up_the_rest(self) -> None:
        project = make_repository(self.root / "web", "https://git.example.com/team/web.git")
        with self.on("a") as store:
            memory = Memory(store, agent="codex", clock=Clock())
            waiting = [memory.remember(f"The web app's service {number} listens on port 80{number}.", scope="project",
                                       project_path=project).record.id for number in range(3)]
            store.connection.execute("DELETE FROM changes WHERE tbl = 'projects'")  # the project was never sent
            record_id = self.remember(store, "The DNS server is dns-1.")
            with mock.patch.object(connected, "BATCH", 2):
                self.assertIsNone(connected.sync_now(store).problem)
        self.assertEqual(self.on_server(record_id), "active")
        self.sync("a")
        self.assertEqual([self.on_server(item) for item in waiting], ["active"] * 3)
        with self.on("a") as store:
            self.assertFalse(sync.has_pending(store))

    def test_fetching_leaves_this_computers_unsent_change_alone(self) -> None:
        with self.on("a") as store:
            record_id = self.remember(store, "The build server is build-1.")
        self.sync("a")
        self.sync("b")
        with self.on("b") as store:
            Memory(store, agent="codex", clock=Clock("2026-10-01T13:00:00Z")).forget(record_id, reason="moved")
            connected.pull(store, connected.client_for(connected.load(), None))
            self.assertEqual(store.get(record_id).status, "retired")
        self.sync("b")
        self.sync("a")
        with self.on("a") as store:
            self.assertEqual(store.get(record_id).status, "retired")

    def test_a_change_made_here_just_before_a_fetched_page_is_saved_is_kept(self) -> None:
        with self.on("a") as store:
            record_id = self.remember(store, "The build server is build-1.")
        self.sync("a")
        self.sync("b")
        with self.on("a") as store:
            Memory(store, agent="codex", clock=Clock("2026-10-01T13:00:00Z")).confirm(record_id)
        self.sync("a")
        apply_pulled = sync.apply_pulled

        def after_a_forget(target, changes, **options):
            other = Store.open(database_path())  # another process on this computer, such as an agent's tool call
            try:
                Memory(other, agent="claude-code", clock=Clock("2026-10-01T14:00:00Z")).forget(record_id, reason="gone")
            finally:
                other.close()
            return apply_pulled(target, changes, **options)

        with self.on("b") as store:
            with mock.patch.object(sync, "apply_pulled", side_effect=after_a_forget):
                connected.pull(store, connected.client_for(connected.load(), None))
            self.assertEqual(store.get(record_id).status, "retired")
        self.sync("b")
        self.assertEqual(self.on_server(record_id), "retired")

    def test_when_two_computers_change_one_memory_the_newer_change_wins_on_both(self) -> None:
        with self.on("a") as store:
            record_id = self.remember(store, "The build server is build-1.")
        self.sync("a")
        self.sync("b")
        with self.on("a") as store:
            Memory(store, agent="codex", clock=Clock("2026-10-01T14:00:00Z")).forget(record_id, reason="newer")
        with self.on("b") as store:
            Memory(store, agent="codex", clock=Clock("2026-10-01T13:00:00Z")).forget(record_id, reason="older")
        self.sync("a")
        self.sync("b")
        for computer in ("a", "b"):
            with self.on(computer) as store:
                self.assertEqual(store.connection.execute(
                    "SELECT retired_reason FROM records WHERE id = ?", (record_id,)).fetchone()[0], "newer", computer)
                self.assertFalse(sync.has_pending(store))

    def test_the_same_memory_learned_on_both_computers_stays_one(self) -> None:
        with self.on("a") as store:
            first = self.remember(store, "The build server is build-1.")
        with self.on("b") as store:
            second = self.remember(store, "The build server is build-1.")
        self.sync("a")
        self.sync("b")
        with self.on("b") as store:
            row = store.get(second)
            self.assertEqual((row.status, row.superseded_by), ("superseded", first))
            self.assertEqual(self.recall(store, "build server").count("build-1"), 1)

    def test_use_on_a_computer_counts_on_the_server(self) -> None:
        with self.on("a") as store:
            record_id = self.remember(store, "The build server is build-1.")
        self.sync("a")
        with self.on("b") as store:
            self.sync("b")
            self.recall(store, "build server")
        self.sync("b")
        store = self.server.open()
        try:
            count = store.connection.execute("SELECT recall_count FROM records WHERE id = ?", (record_id,)).fetchone()[0]
        finally:
            store.close()
        self.assertEqual(count, 1)

    def test_a_removed_agent_is_told_so(self) -> None:
        store = self.server.open()
        try:
            for connection in accounts.connections(store):
                if connection["computer"] is not None and connection["name"].startswith("a "):
                    accounts.remove(store, connection["id"], now=self.server.clock())
        finally:
            store.close()
        report = self.sync("a")
        self.assertEqual(report.status, 401)

    def test_only_one_computer_at_a_time_tidies_up(self) -> None:
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "a")}):
            with connected.maintenance_turn() as mine:
                self.assertTrue(mine)
                with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "b")}):
                    with connected.maintenance_turn() as theirs:
                        self.assertFalse(theirs)
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "b")}):
            with connected.maintenance_turn() as theirs:
                self.assertTrue(theirs)
        self.stop_server()
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "b")}):
            with connected.maintenance_turn() as offline:
                self.assertFalse(offline)
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "local")}):
            with connected.maintenance_turn() as alone:
                self.assertTrue(alone)
                self.assertTrue(connected.renew_maintenance_turn())

    def test_a_long_tidy_up_keeps_its_turn_from_step_to_step(self) -> None:
        from datetime import datetime, timedelta, timezone

        from knowitall2.server import iso

        start = datetime.now(timezone.utc)
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "a")}):
            with connected.maintenance_turn() as mine:
                self.assertTrue(mine)
                # Maintenance took most of the lease; the catalogue comes next.
                self.server.clock = lambda: iso(start + timedelta(seconds=connected.LEASE_SECONDS - 60))
                self.assertTrue(connected.renew_maintenance_turn())
                self.server.clock = lambda: iso(start + timedelta(seconds=connected.LEASE_SECONDS + 600))
                with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "b")}):
                    with connected.maintenance_turn() as theirs:
                        self.assertFalse(theirs)
                    self.assertFalse(connected.renew_maintenance_turn())

    def test_a_turn_that_ran_out_and_was_taken_meanwhile_is_not_renewed(self) -> None:
        # Codex design review, 2026-12-02: renewing quietly began a new turn after another computer's whole turn.
        from datetime import datetime, timedelta, timezone

        from knowitall2.server import iso

        start = datetime.now(timezone.utc)
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "a")}):
            with connected.maintenance_turn() as mine:
                self.assertTrue(mine)
                self.server.clock = lambda: iso(start + timedelta(seconds=connected.LEASE_SECONDS + 60))
                with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "b")}):
                    with connected.maintenance_turn() as theirs:
                        self.assertTrue(theirs)
                self.assertFalse(connected.renew_maintenance_turn())
                self.assertFalse(mine.still_ours())
            # Nobody else took it: a turn that ran out is still this computer's to renew.
            self.server.clock = lambda: iso(start + timedelta(seconds=3 * connected.LEASE_SECONDS))
            with connected.maintenance_turn() as again:
                self.server.clock = lambda: iso(start + timedelta(seconds=5 * connected.LEASE_SECONDS))
                self.assertTrue(again.renew())

    def test_a_turn_that_may_have_changed_the_memory_is_let_go_only_once_that_was_sent(self) -> None:
        # Codex implementation review, 2026-12-02: an error after maintenance changed the memory (its state not
        # saved, say) let the turn go before the changes reached the server.
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "a")}):
            with self.assertRaises(RuntimeError):
                with connected.maintenance_turn() as mine:
                    mine.working()
                    raise RuntimeError("the learner state could not be saved")
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "b")}):
            with connected.maintenance_turn() as theirs:
                self.assertFalse(theirs)   # kept until it runs out
        # Sent and confirmed, the turn is let go at once.
        self.server.clock = lambda: "2099-01-01T00:00:00Z"   # the kept turn ran out
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "a")}):
            with connected.maintenance_turn() as mine:
                self.assertTrue(mine)
                mine.working()
                mine.published()
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "b")}):
            with connected.maintenance_turn() as theirs:
                self.assertTrue(theirs)

    def test_a_store_error_during_a_sync_is_reported_and_the_next_sync_works(self) -> None:
        with self.on("a") as store:
            record_id = self.remember(store, "The build server is build-1.")
        self.sync("a")
        apply_pulled = sync.apply_pulled

        def with_an_orphan(target, changes, **options):
            return apply_pulled(target, [*changes, ORPHAN], **options)

        journal._last_problem.clear()
        with self.on("b") as store:
            with mock.patch.object(sync, "apply_pulled", side_effect=with_an_orphan):
                report = connected.sync_now(store)
            self.assertIn("memory store", report.problem)
            self.assertIn("FOREIGN KEY constraint failed", report.problem)
            self.assertFalse(store.connection.in_transaction)
            self.assertIsNone(store.get(record_id))
            with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "b")}):
                self.assertIn("FOREIGN KEY", connected.read_status()["problem"])
                self.assertIn("FOREIGN KEY", journal.read_problems()[-1]["message"])
            self.assertEqual(connected.sync_now(store).received, 1)
            self.assertIn("build-1", self.recall(store, "build server"))

    def test_a_quiet_sync_leaves_no_transaction_open_after_a_store_error(self) -> None:
        def fails_inside_a_transaction(store, **options):
            store.connection.execute("BEGIN IMMEDIATE")
            raise sqlite3.OperationalError("disk I/O error")

        with self.on("a") as store:
            with mock.patch.object(connected, "sync_now", side_effect=fails_inside_a_transaction):
                self.assertIsNone(connected.share_quietly(store))
            self.assertFalse(store.connection.in_transaction)

    def test_a_sync_while_another_runs_asks_it_to_go_round_again(self) -> None:
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "a")}):
            with connected.SyncLock():
                store = Store.open(database_path())
                try:
                    self.assertTrue(connected.sync_now(store).skipped)
                finally:
                    store.close()
                self.assertTrue((connected.folder() / "sync.again").exists())


class ConnectFailureTests(TwoComputers):
    def test_a_store_failure_while_connecting_leaves_the_computer_unconnected_and_a_retry_connects_it(self) -> None:
        # Review 2026-10-04, S-8: the computer counted as connected before it noted its changes.
        with self.on("a") as store:
            record_id = self.remember(store, "The build server is build-1.")
        with mock.patch.object(sync, "set_tracking", side_effect=sqlite3.OperationalError("database is locked")), \
                self.assertRaises(sqlite3.OperationalError):
            self.connect("a")
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "a")}):
            self.assertIsNone(connected.load())
        report = self.connect("a")
        self.assertTrue(report["first"])
        self.assertEqual(self.on_server(record_id), "active")


class SettlingTests(TwoComputers):
    def test_a_failure_after_the_server_settles_a_change_leaves_it_to_be_sent_again(self) -> None:
        with self.on("a") as store:
            record_id = self.remember(store, "The build server is build-1.")
        self.connect("a")
        self.connect("b", upload=False)
        with self.on("b") as store:
            Memory(store, agent="codex", clock=Clock("2026-10-01T13:00:00Z")).forget(record_id, reason="moved")
        self.sync("b")
        with self.on("a") as store:  # an older edit here, not yet sent: the server keeps b's newer version
            store.connection.execute("UPDATE records SET text = ?, updated_at = ? WHERE id = ?",
                                     ("The build server is build-1 (older).", "2026-10-01T12:30:00Z", record_id))
        original, failed = sync.apply_pulled, []

        def fails_once(store, changes, **options):
            if "cursor" not in options and changes and not failed:  # the server's version of a sent change
                failed.append(True)
                raise sqlite3.OperationalError("database is locked")
            return original(store, changes, **options)

        with mock.patch.object(connected.sync, "apply_pulled", fails_once):
            self.assertIn("locked", self.sync("a").problem)
        with self.on("a") as store:
            self.assertTrue(sync.has_pending(store))  # not settled: it goes again
        self.assertIsNone(self.sync("a").problem)
        with self.on("a") as store:
            self.assertEqual(store.get(record_id).status, "retired")
            self.assertFalse(sync.has_pending(store))
        self.assertEqual(self.on_server(record_id), "retired")


class ServerWentBackTests(TwoComputers):
    """The server's memory goes back: a backup put back, or a new, empty volume."""

    def setUp(self) -> None:
        super().setUp()
        self.connect("a")
        self.connect("b", upload=False)

    def server_texts(self) -> set[str]:
        store = self.server.open()
        try:
            return {row[0] for row in store.connection.execute("SELECT text FROM records WHERE status = 'active'")}
        finally:
            store.close()

    def texts(self, computer: str) -> set[str]:
        with self.on(computer) as store:
            return {row[0] for row in store.connection.execute("SELECT text FROM records WHERE status = 'active'")}

    def replace_server_database(self, source: Path | None) -> None:
        """Stop the server, put ``source`` in place of its database (None: a new volume), and start it again."""

        self.stop_server()
        home = self.root / "server"
        if source is None:
            for path in list(home.iterdir()):
                if path.is_file():
                    path.unlink()
        else:
            for suffix in ("", "-wal", "-shm"):
                (home / f"knowitall2.db{suffix}").unlink(missing_ok=True)
            (home / "knowitall2.db").write_bytes(source.read_bytes())
        self.start_server()

    def test_a_backup_put_back_brings_every_computer_and_the_server_together_again(self) -> None:
        from knowitall2.server import backups

        with self.on("a") as store:
            self.remember(store, "The build server is build-1.")
        self.sync("a")
        self.sync("b")
        backup = self.root / "backup.db"
        backups.copy_database(self.server.database, backup)
        with self.on("a") as store:
            self.remember(store, "The NAS is nas01.")
            self.remember(store, "The CI runner is runner-3.")
        self.sync("a")
        self.sync("b")
        self.replace_server_database(backup)  # no restart between the backup and putting it back
        with self.on("a") as store:
            self.remember(store, "The VPN gateway is vpn-2.")
        for _ in range(2):
            for computer in ("a", "b"):
                self.assertIsNone(self.sync(computer).problem)
        expected = {"The build server is build-1.", "The NAS is nas01.", "The CI runner is runner-3.",
                    "The VPN gateway is vpn-2."}
        self.assertEqual(self.server_texts(), expected)
        self.assertEqual(self.texts("a"), expected)
        self.assertEqual(self.texts("b"), expected)

    def test_a_new_volume_gets_every_computers_memory_back_after_reconnecting(self) -> None:
        with self.on("a") as store:
            self.remember(store, "The build server is build-1.")
        self.sync("a")
        self.sync("b")
        self.replace_server_database(None)
        self.assertEqual(self.sync("a").status, 401)
        self.connect("a")  # what the sync's message tells the user to do
        self.connect("b", upload=False)
        with self.on("b") as store:
            self.remember(store, "The DNS server is dns1.")
        for _ in range(2):
            for computer in ("a", "b"):
                report = self.sync(computer)
                self.assertIsNone(report.problem)
        expected = {"The build server is build-1.", "The DNS server is dns1."}
        self.assertEqual(self.server_texts(), expected)
        self.assertEqual(self.texts("a"), expected)
        self.assertEqual(self.texts("b"), expected)

    def test_the_epoch_stays_while_the_same_database_restarts(self) -> None:
        first = self.server.epoch
        self.stop_server()
        self.start_server()
        self.assertEqual(self.server.epoch, first)
        with self.on("a") as store:
            self.remember(store, "The build server is build-1.")
            report = connected.sync_now(store)
        self.assertFalse(report.resent)

    def test_a_server_whose_newest_change_is_behind_this_computer_is_sent_everything(self) -> None:
        with self.on("a") as store:
            self.remember(store, "The build server is build-1.")
            connected.sync_now(store)
            store.set_meta(sync.CURSOR_KEY, "999")  # as after a whole computer was put back, file and database
            report = connected.sync_now(store)
        self.assertTrue(report.resent)
        self.assertIn("gone back", report.describe())


class NudgeTests(TwoComputers):
    def test_nothing_starts_on_a_computer_that_is_not_connected(self) -> None:
        launcher = mock.Mock()
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "a")}):
            self.assertFalse(connected.nudge("codex", launcher=launcher))
        launcher.assert_not_called()

    def test_a_sync_starts_when_due_and_not_again_right_away(self) -> None:
        self.connect("a")
        launcher = mock.Mock()
        with self.on("a") as store:
            self.assertTrue(connected.nudge("codex", store=store, launcher=launcher, now=10_000_000_000))
            command = launcher.call_args[0][0]
            self.assertEqual(command[-4:], ["sync", "--quiet", "--agent", "codex"])
            self.assertFalse(connected.nudge("codex", store=store, launcher=launcher))
            self.remember(store, "The build server is build-1.")
            self.assertTrue(connected.nudge("codex", store=store, launcher=launcher, pull=False))
        self.assertEqual(launcher.call_count, 2)


class DeletedReviewTests(TwoComputers):
    def test_a_computer_that_missed_a_delete_drops_its_version_and_can_make_the_row_again(self) -> None:
        # Codex design review, 2026-12-02: its version came from before the delete and must not bring it back.
        key = "maintenance-failed:member:k-1:v"
        self.connect("a")
        self.connect("b")
        with self.on("a") as store:
            with store.transaction():
                store.record_review(key, scope_key="maintenance:failed", outcome="failed", now=NOW)
            self.assertIsNone(connected.sync_now(store).problem)
        with self.on("b") as store:
            self.assertIsNone(connected.sync_now(store).problem)
            with store.transaction():
                store.delete_review(key)   # its review completed
            self.assertIsNone(connected.sync_now(store).problem)
        with self.on("a") as store:
            with store.transaction():
                store.record_review(key, scope_key="maintenance:failed", outcome="failed", now="2026-12-02T10:00:00Z")
            self.assertIsNone(connected.sync_now(store).problem)
            self.assertIsNone(store.review(key))
            self.assertEqual([], sync.pending_operations(store))
        server = self.server.open()
        try:
            self.assertIsNone(sync.read_row(server.connection, sync.table_for("reviews"), key))
        finally:
            server.close()
        # Made again after it knows of the delete, the row is a new version and is kept.
        with self.on("a") as store:
            with store.transaction():
                store.record_review(key, scope_key="maintenance:failed", outcome="failed", now="2026-12-02T11:00:00Z")
            self.assertIsNone(connected.sync_now(store).problem)
        with self.on("b") as store:
            connected.sync_now(store)
            self.assertEqual("2026-12-02T11:00:00Z", store.review(key)["reviewed_at"])


class LostReplyTests(TwoComputers):
    def test_a_refusal_whose_reply_was_lost_deletes_the_row_when_sent_again(self) -> None:
        # Codex implementation review, 2026-12-02: the push alone (no pull) applies the delete, the server's
        # number for it, and the acknowledgement together.
        key = "maintenance-failed:member:k-1:v"
        self.connect("a")
        self.connect("b")
        with self.on("a") as store:
            with store.transaction():
                store.record_review(key, scope_key="maintenance:failed", outcome="failed", now=NOW)
            connected.sync_now(store)
        with self.on("b") as store:
            connected.sync_now(store)
            with store.transaction():
                store.delete_review(key)
            connected.sync_now(store)
        with self.on("a") as store:
            with store.transaction():
                store.record_review(key, scope_key="maintenance:failed", outcome="failed", now="2026-12-02T10:00:00Z")
            [operation] = sync.pending_operations(store)
            server = self.server.open()
            try:   # the server answered, and the answer never arrived
                [lost] = exchange.apply_operations(server, self.connection_id("a"), [operation], now=NOW)
                deleted = server.connection.execute(
                    "SELECT MAX(seq) FROM changes WHERE tbl = 'reviews' AND key = ? AND op = 'delete'",
                    (key,)).fetchone()[0]
            finally:
                server.close()
            self.assertEqual(("kept_newer", True), (lost["result"], lost.get("deleted")))
            remote = connected.client_for(connected.load(), None)
            connected.push(store, remote, remote.hello().get("columns") or {})
            self.assertIsNone(store.review(key))
            self.assertEqual([], sync.pending_operations(store))
            self.assertEqual(deleted, store.connection.execute(
                "SELECT seq FROM sync_seen WHERE tbl = 'reviews' AND key = ?", (key,)).fetchone()[0])

    def connection_id(self, computer: str) -> str:
        store = self.server.open()
        try:
            return next(connection["id"] for connection in accounts.connections(store)
                        if connection["name"].startswith(f"{computer} "))
        finally:
            store.close()


class NewerServerTests(unittest.TestCase):
    def test_a_kind_of_data_this_version_does_not_know_is_skipped(self) -> None:
        store = Store.in_memory()
        try:
            changes = [{"table": "gadgets", "key": "g-1", "op": "upsert", "row": {"id": "g-1"}, "seq": 3},
                       {"table": "projects", "key": "prj-1", "op": "upsert", "seq": 4,
                        "row": {"id": "prj-1", "name": "web", "remote": None, "created_at": NOW, "last_seen_at": NOW}}]
            self.assertEqual(sync.apply_pulled(store, changes, cursor=4), 1)
            self.assertEqual(store.get_meta(sync.CURSOR_KEY), "4")
        finally:
            store.close()

    def test_columns_this_version_does_not_know_are_left_out(self) -> None:
        store = Store.in_memory()
        try:
            row = {"id": "prj-1", "name": "web", "remote": None, "created_at": NOW, "last_seen_at": NOW,
                   "colour": "blue"}
            sync.apply_pulled(store, [{"table": "projects", "key": "prj-1", "op": "upsert", "row": row, "seq": 4}])
            self.assertEqual(store.connection.execute("SELECT name FROM projects").fetchone()[0], "web")
            self.assertEqual(store.connection.execute("SELECT seq FROM sync_seen").fetchone()[0], 4)
        finally:
            store.close()

    def test_changes_to_a_newer_schema_are_sent_without_what_an_older_server_lacks(self) -> None:
        operations = [{"op_id": "o-1", "table": "records", "key": "k-1", "op": "upsert",
                       "row": {"id": "k-1", "source_computer": "desk", "text": "x"}},
                      {"op_id": "o-2", "table": "gadgets", "key": "g-1", "op": "upsert", "row": {}}]
        fitted = connected._fit(operations, {"records": ["id", "text"]})
        self.assertEqual(fitted, [{"op_id": "o-1", "table": "records", "key": "k-1", "op": "upsert",
                                   "row": {"id": "k-1", "text": "x"}}])


class PulledDeleteTests(unittest.TestCase):
    def test_only_a_table_the_server_deletes_from_loses_rows(self) -> None:
        store = Store.in_memory()
        try:
            record = {"id": "r-1", "kind": "fact", "text": "The NAS is nas01.", "subjects": "[]", "tags": "[]",
                      "scope": "global", "project_id": None, "status": "active", "verification": "observed",
                      "source_kind": "agent", "content_hash": "h-1", "created_at": NOW, "updated_at": NOW}
            review = {"fingerprint": "f-1", "scope_key": "global", "reviewed_at": NOW, "outcome": "reviewed",
                      "failures": 0}
            sync.apply_pulled(store, [{"table": "records", "key": "r-1", "op": "upsert", "row": record, "seq": 1},
                                      {"table": "reviews", "key": "f-1", "op": "upsert", "row": review, "seq": 2}])
            journal._last_problem.clear()
            changed = sync.apply_pulled(store, [{"table": "records", "key": "r-1", "op": "delete", "seq": 3},
                                                {"table": "reviews", "key": "f-1", "op": "delete", "seq": 4}])
            self.assertEqual(changed, 1)
            self.assertEqual(store.get("r-1").status, "active")
            self.assertIsNone(store.connection.execute("SELECT 1 FROM reviews").fetchone())
            self.assertTrue(any("r-1" in problem["message"] for problem in journal.read_problems()))
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
