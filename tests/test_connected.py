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


class ReplacementTransitionTests(TwoComputers):
    """Review finding F8 (2026-12-02): a memory marked replaced by one the server refused left neither in use."""

    def refusing(self, *keys: str):
        """The server refuses any version of these memories, as a stricter screen would."""

        real = exchange.screen_row

        def screen(table, row, existing):
            if table.name == "records" and row.get("id") in keys:
                raise sync.SyncError("refused for the test")
            return real(table, row, existing)

        return mock.patch.object(exchange, "screen_row", screen)

    def replace(self, store: Store, old: str, text: str) -> str:
        return Memory(store, agent="codex", clock=Clock(NOW)).remember(text, project_path=self.plain,
                                                                       replaces=old).record.id

    def test_a_refused_replacement_keeps_the_memory_it_replaces_in_use_everywhere(self) -> None:
        self.connect("a")
        self.connect("b")
        with self.on("a") as store:
            old = self.remember(store, "The build server is build-1.")
            connected.sync_now(store)
            new = self.replace(store, old, "The build server is build-2.")
        with self.refusing(new):
            self.sync("a")
        self.assertEqual(("active", None), (self.on_server(old), self.on_server(new)))
        with self.on("a") as store:
            waiting = {item["key"]: item for item in sync.rejections(store)}
        self.assertEqual(["records", new], waiting[old]["waits_for"])
        self.sync("b")
        with self.on("b") as store:
            self.assertIn("build-1", self.recall(store, "build server"))
        # Once the replacement is sent again and accepted, the step it waited for follows.
        with self.on("a") as store:
            sync.resolve_rejection(store, waiting[new]["id"], retry=True)
            report = connected.sync_now(store)
            self.assertEqual((report.problem, sync.rejections(store)), (None, []))
        self.assertEqual(("superseded", "active"), (self.on_server(old), self.on_server(new)))

    def test_a_chain_of_replacements_comes_back_step_by_step(self) -> None:
        self.connect("a")
        with self.on("a") as store:
            first = self.remember(store, "The build server is build-1.")
            connected.sync_now(store)
            second = self.replace(store, first, "The build server is build-2.")
            third = self.replace(store, second, "The build server is build-3.")
        with self.refusing(third):
            self.sync("a")
        self.assertEqual(("active", None, None), tuple(map(self.on_server, (first, second, third))))
        with self.on("a") as store:
            waiting = {item["key"]: item for item in sync.rejections(store)}
            self.assertEqual((["records", second], ["records", third]),
                             (waiting[first]["waits_for"], waiting[second]["waits_for"]))
            sync.resolve_rejection(store, waiting[third]["id"], retry=True)
            connected.sync_now(store)
            self.assertEqual([], sync.rejections(store))
        self.assertEqual(("superseded", "superseded", "active"), tuple(map(self.on_server, (first, second, third))))

    def test_a_memory_replaced_by_one_whose_update_was_refused_stays_in_use(self) -> None:
        # The replacement existed on the server, but the update it was replaced for did not.
        self.connect("a")
        with self.on("a") as store:
            old = self.remember(store, "The build server is build-1.")
            fuller = self.remember(store, "The build server is build-1 and runs Jenkins.")
            connected.sync_now(store)
            with store.transaction():
                store.set_tags(fuller, ["ci"], now=NOW)
                store.supersede(old, fuller, reason="merged into the fuller one", now=NOW)
        with self.refusing(fuller):
            self.sync("a")
        self.assertEqual(("active", "active"), (self.on_server(old), self.on_server(fuller)))


class TurnWritesTests(TwoComputers):
    """Review finding F5 (2026-12-02): a maintenance turn is published by how the server settled its own changes."""

    def test_only_the_turns_own_connection_is_noted_and_any_process_settles_it(self) -> None:
        self.connect("a")
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "a")}):
            turn_store, chat_store = Store.open(database_path()), Store.open(database_path())
            try:
                turn = sync.capture_turn_writes(turn_store)
                ours = self.remember(turn_store, "The alpha mirror is mirror-1.")
                self.remember(chat_store, "The beta mirror is mirror-2.")   # an agent's chat, meanwhile
                noted = [row[0] for row in turn_store.connection.execute("SELECT key FROM turn_writes")]
                self.assertEqual([ours], noted)
                self.assertEqual(1, sync.turn_outcome(turn_store, turn)["pending"])
                connected.sync_now(chat_store)   # another process's sync sends it
                self.assertEqual({"pending": 0, "accepted": 1, "overridden": 0, "refused": 0},
                                 sync.turn_outcome(turn_store, turn))
                sync.stop_capture(turn_store)
                self.remember(turn_store, "The gamma mirror is mirror-3.")
                self.assertEqual(1, turn_store.connection.execute("SELECT COUNT(*) FROM turn_writes").fetchone()[0])
            finally:
                turn_store.close()
                chat_store.close()

    def test_a_refused_change_of_the_turn_counts_and_an_older_refusal_does_not(self) -> None:
        self.connect("a")
        real = exchange.screen_row

        def refuse(text):
            def screen(table, row, existing):
                if table.name == "records" and text in str(row.get("text")):
                    raise sync.SyncError("refused for the test")
                return real(table, row, existing)
            return mock.patch.object(exchange, "screen_row", screen)

        with self.on("a") as store:
            self.remember(store, "The old mirror is mirror-0.")
            with refuse("mirror-0"):
                connected.sync_now(store)
            self.assertEqual(1, len(sync.rejections(store)))   # set aside before the turn
            turn = sync.capture_turn_writes(store)
            self.remember(store, "The alpha mirror is mirror-1.")
            connected.sync_now(store)
            self.assertEqual({"pending": 0, "accepted": 1, "overridden": 0, "refused": 0},
                             sync.turn_outcome(store, turn))
            turn = sync.capture_turn_writes(store)
            self.remember(store, "The beta mirror is mirror-2.")
            with refuse("mirror-2"):
                connected.sync_now(store)
            self.assertEqual({"pending": 0, "accepted": 0, "overridden": 0, "refused": 1},
                             sync.turn_outcome(store, turn))


class DependencyTests(TwoComputers):
    """What a change waits for holds across batches, retries and turns."""

    def test_a_retirement_waits_for_its_replacements_change_and_is_set_aside_when_it_was_overridden(self) -> None:
        self.connect("a")
        self.connect("b")
        with self.on("a") as store:
            old = self.remember(store, "The build server is build-1.")
            fuller = self.remember(store, "The build server is build-1 and runs Jenkins.")
            connected.sync_now(store)
        self.sync("b")
        with self.on("b") as store:   # another computer changes the replacement later
            with store.transaction():
                store.set_tags(fuller, ["b"], now="2026-12-03T12:00:00Z")
            connected.sync_now(store)
        with self.on("a") as store:   # this one, not having seen it, rewords it earlier and retires the other into it
            with store.transaction():
                store.connection.execute("UPDATE records SET text = ?, updated_at = ? WHERE id = ?",
                                         ("The build server is build-1, which runs Jenkins and Gradle.",
                                          "2026-12-02T12:00:00Z", fuller))
                store.supersede(old, fuller, reason="merged into the fuller one", now="2026-12-02T12:00:00Z")
            connected.sync_now(store)
            waiting = {item["key"]: item for item in sync.rejections(store)}
        self.assertEqual("active", self.on_server(old))
        self.assertEqual(["records", fuller], waiting[old]["waits_for"])
        # Retried by itself, it still waits for that change, which the server never took.
        with self.on("a") as store:
            sync.resolve_rejection(store, waiting[old]["id"], retry=True)
            connected.sync_now(store)
            self.assertIn(old, {item["key"] for item in sync.rejections(store)})
        self.assertEqual("active", self.on_server(old))

    def test_a_turns_change_undone_here_before_the_sync_is_not_published(self) -> None:
        self.connect("a")
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "a")}):
            turn_store, app_store = Store.open(database_path()), Store.open(database_path())
            try:
                kept = self.remember(turn_store, "The build server is build-1.")
                newer = self.remember(turn_store, "The build server is build-2.")
                connected.sync_now(turn_store)
                turn = sync.capture_turn_writes(turn_store)
                with turn_store.transaction():
                    turn_store.supersede(kept, newer, reason="maintenance: outdated", now=NOW)
                Memory(app_store, agent="app").restore(kept, by_user=True)   # the user, in the app, before the sync
                sync.stop_capture(turn_store)
                connected.sync_now(turn_store)
                self.assertEqual("active", self.on_server(kept))
                self.assertEqual({"pending": 0, "accepted": 0, "overridden": 1, "refused": 0},
                                 sync.turn_outcome(turn_store, turn))
            finally:
                turn_store.close()
                app_store.close()

    def test_a_receipt_written_with_a_turns_change_undone_here_does_not_reach_the_server(self) -> None:
        # The turn's write counted overridden but its receipt went as accepted.
        self.connect("a")
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "a")}):
            turn_store, app_store = Store.open(database_path()), Store.open(database_path())
            try:
                kept = self.remember(turn_store, "The build server is build-1.")
                newer = self.remember(turn_store, "The build server is build-2.")
                with turn_store.transaction():
                    turn_store.record_review("maintenance:test-request", scope_key="maintenance:test",
                                             outcome="reviewed", now=NOW)
                connected.sync_now(turn_store)
                sync.capture_turn_writes(turn_store)
                with turn_store.transaction():
                    turn_store.supersede(kept, newer, reason="maintenance: outdated", now=NOW)
                    turn_store.record_review("maintenance:test-pair", scope_key="maintenance:test",
                                             outcome="reviewed", now=NOW)
                    turn_store.delete_review("maintenance:test-request")
                Memory(app_store, agent="codex").restore(kept)   # an agent's restore keeps its label
                sync.stop_capture(turn_store)
                connected.sync_now(turn_store)
                self.assertEqual("active", self.on_server(kept))
            finally:
                turn_store.close()
                app_store.close()
        server = self.server.open()
        try:
            reviews = sync.table_for("reviews")
            self.assertIsNone(sync.read_row(server.connection, reviews, "maintenance:test-pair"))
            self.assertIsNotNone(sync.read_row(server.connection, reviews, "maintenance:test-request"))
        finally:
            server.close()

    def test_settlements_a_waiting_change_needs_are_kept_past_their_age(self) -> None:
        with self.on("a") as store:
            sync.set_tracking(store, True)
            with store.transaction():
                store.connection.execute("INSERT INTO change_settled (tbl, key, through, outcome, at) VALUES "
                                         "('records', 'k-needed', 5, 'overridden', '2026-01-01T00:00:00Z'), "
                                         "('records', 'k-old', 6, 'accepted', '2026-01-01T00:00:00Z')")
                store.connection.execute("INSERT INTO change_after (tbl, key, seq, dep_tbl, dep_key, dep_seq) "
                                         "VALUES ('records', 'k-waiting', 9, 'records', 'k-needed', 5)")
                store.connection.execute("INSERT INTO change_settled (tbl, key, through, outcome, at) VALUES "
                                         "('records', 'k-second', 7, 'refused', '2026-01-01T00:00:00Z')")
                # A row set aside whose second prerequisite's own refusal was dismissed since.
                sync.quarantine(store, {"op_id": "x", "table": "reviews", "key": "r-1", "op": "upsert"}, "test",
                                waits_for=("records", "k-first"), waits_seq=3,
                                waits=[["records", "k-first", 3, None], ["records", "k-second", 7, None]])
                sync.forget_settled(store, before="2026-06-01T00:00:00Z")
            left = sorted(row[0] for row in store.connection.execute("SELECT key FROM change_settled"))
        self.assertEqual(["k-needed", "k-second"], left)

    def test_a_receipt_set_aside_stays_aside_when_a_later_edit_of_its_memory_is_accepted(self) -> None:
        # The tag edit's acceptance let the receipt go though the retirement it
        # was written with never reached the server.
        self.connect("a")
        self.connect("b")
        with self.on("a") as store:
            old = self.remember(store, "The build server is build-1.")
            fuller = self.remember(store, "The build server is build-1 and runs Jenkins.")
            connected.sync_now(store)
        self.sync("b")
        with self.on("b") as store:
            with store.transaction():
                store.set_tags(old, ["b"], now="2026-12-03T12:00:00Z")
            connected.sync_now(store)
        with self.on("a") as store:
            sync.capture_turn_writes(store)
            with store.transaction():
                store.supersede(old, fuller, reason="maintenance: outdated", now="2026-12-02T12:00:00Z")
                store.record_review("maintenance:test-pair", scope_key="maintenance:test", outcome="reviewed",
                                    now="2026-12-02T12:00:00Z")
            sync.stop_capture(store)
            connected.sync_now(store)
            self.assertIn("maintenance:test-pair", {item["key"] for item in sync.rejections(store)})
            with store.transaction():
                store.set_tags(old, ["a", "b"], now="2026-12-04T12:00:00Z")
            connected.sync_now(store)
            self.assertIn("maintenance:test-pair", {item["key"] for item in sync.rejections(store)})
        server = self.server.open()
        try:
            self.assertIsNone(sync.read_row(server.connection, sync.table_for("reviews"), "maintenance:test-pair"))
        finally:
            server.close()
        self.assertEqual("active", self.on_server(old))

    def test_a_retirement_waits_for_what_its_replacement_said_not_a_later_version(self) -> None:
        # The replacement changed again before the sync, so the server got
        # another version of it than the one the memory was retired into.
        self.connect("a")
        with self.on("a") as store:
            old = self.remember(store, "The build server is build-1.")
            connected.sync_now(store)
            new = Memory(store, agent="codex", clock=Clock(NOW)).remember(
                "The build server is build-2.", project_path=self.plain, replaces=old).record.id
            with store.transaction():
                store.connection.execute("UPDATE records SET text = ?, updated_at = ? WHERE id = ?",
                                         ("The mail server is mail-2.", "2026-12-02T12:00:00Z", new))
            connected.sync_now(store)
            waiting = {item["key"]: item for item in sync.rejections(store)}
        self.assertEqual(("active", "active"), (self.on_server(old), self.on_server(new)))
        self.assertEqual(["records", new], waiting[old]["waits_for"])
        # Retried by itself, it still waits for what the replacement said then, which the server never got.
        with self.on("a") as store:
            sync.resolve_rejection(store, waiting[old]["id"], retry=True)
            connected.sync_now(store)
            self.assertIn(old, {item["key"] for item in sync.rejections(store)})
        self.assertEqual("active", self.on_server(old))

    def test_a_receipt_waits_for_every_change_it_was_written_with_through_a_retry(self) -> None:
        # The receipt kept only its first unmet prerequisite.
        self.connect("a")
        real = exchange.screen_row

        def refusing(*keys):
            def screen(table, row, existing):
                if table.name == "records" and row.get("id") in keys:
                    raise sync.SyncError("refused for the test")
                return real(table, row, existing)
            return mock.patch.object(exchange, "screen_row", screen)

        with self.on("a") as store:
            first = self.remember(store, "The build server is build-1.")
            second = self.remember(store, "The mail relay is mx01.")
            connected.sync_now(store)
            sync.capture_turn_writes(store)
            with store.transaction():
                store.set_tags(first, ["ci"], now=NOW)
                store.set_tags(second, ["mail"], now=NOW)
                store.record_review("maintenance:test-receipt", scope_key="maintenance:test", outcome="reviewed",
                                    now=NOW)
            sync.stop_capture(store)
            with refusing(first, second):
                connected.sync_now(store)
            waiting = {item["key"]: item for item in sync.rejections(store)}
            named = tuple(waiting["maintenance:test-receipt"]["waits_for"])
            other = second if named == ("records", first) else first
            with refusing(other):   # the one it names is retried and accepted; the other is still refused
                sync.resolve_rejection(store, waiting[named[1]]["id"], retry=True)
                connected.sync_now(store)
            self.assertIn("maintenance:test-receipt", {item["key"] for item in sync.rejections(store)})
        server = self.server.open()
        try:
            self.assertIsNone(sync.read_row(server.connection, sync.table_for("reviews"), "maintenance:test-receipt"))
        finally:
            server.close()

    def test_a_prerequisite_folded_into_another_computers_copy_does_not_count_as_taken(self) -> None:
        # Retried, the new memory arrived as a copy of one another computer saved, and the
        # server keeps it as replaced; the version it holds is not the one the receipt waited for.
        self.connect("a")
        self.connect("b")
        real = exchange.screen_row

        def refusing(*texts):
            def screen(table, row, existing):
                if table.name == "records" and any(text in str(row.get("text")) for text in texts):
                    raise sync.SyncError("refused for the test")
                return real(table, row, existing)
            return mock.patch.object(exchange, "screen_row", screen)

        with self.on("a") as store:
            sync.capture_turn_writes(store)
            with store.transaction():
                created = Memory(store, agent="maintenance", clock=Clock(NOW)).remember(
                    "The mail relay is mx07.", project_path=self.plain).record.id
                store.record_review("maintenance:test-receipt", scope_key="maintenance:test", outcome="reviewed",
                                    now=NOW)
            sync.stop_capture(store)
            with refusing("mx07"):
                connected.sync_now(store)
            waiting = {item["key"]: item for item in sync.rejections(store)}
        self.assertIn("maintenance:test-receipt", waiting)
        with self.on("b") as store:   # another computer saves the same memory, which reaches the server first
            self.remember(store, "The mail relay is mx07.")
            connected.sync_now(store)
        with self.on("a") as store:
            sync.resolve_rejection(store, waiting[created]["id"], retry=True)
            connected.sync_now(store)
            self.assertEqual("superseded", self.on_server(created))
            self.assertIn("maintenance:test-receipt", {item["key"] for item in sync.rejections(store)})
        server = self.server.open()
        try:
            self.assertIsNone(sync.read_row(server.connection, sync.table_for("reviews"), "maintenance:test-receipt"))
        finally:
            server.close()

    def test_a_correction_folded_into_the_same_correction_from_elsewhere_still_retires_the_old_one(self) -> None:
        # The server folds B into another computer's identical C; A -> B -> C is valid,
        # and A must still be retired.
        self.connect("a")
        self.connect("b")
        with self.on("a") as store:
            old = self.remember(store, "The build server is build-1.")
            connected.sync_now(store)
            new = Memory(store, agent="codex", clock=Clock(NOW)).remember(
                "The build server is build-2.", project_path=self.plain, replaces=old).record.id
        with self.on("b") as store:   # the same correction, saved elsewhere, reaches the server first
            self.remember(store, "The build server is build-2.")
            connected.sync_now(store)
        with self.on("a") as store:
            connected.sync_now(store)
            self.assertEqual([], sync.rejections(store))
        self.assertEqual(("superseded", "superseded"), (self.on_server(old), self.on_server(new)))

    def test_a_turns_replacement_folded_elsewhere_still_retires_and_its_receipt_stays_aside(self) -> None:
        # In a maintenance turn the fold marked the turn's write overridden and dropped
        # what the server holds, so the retirement was set aside too.
        self.connect("a")
        self.connect("b")
        with self.on("a") as store:
            old = self.remember(store, "The build server is build-1.")
            connected.sync_now(store)
            sync.capture_turn_writes(store)
            with store.transaction():
                new = Memory(store, agent="maintenance", clock=Clock(NOW)).remember(
                    "The build server is build-2.", project_path=self.plain, replaces=old).record.id
                store.record_review("maintenance:test-receipt", scope_key="maintenance:test", outcome="reviewed",
                                    now=NOW)
            sync.stop_capture(store)
        with self.on("b") as store:   # the same words, saved elsewhere, reach the server first
            self.remember(store, "The build server is build-2.")
            connected.sync_now(store)
        with self.on("a") as store:
            connected.sync_now(store)
            self.assertEqual({"maintenance:test-receipt"}, {item["key"] for item in sync.rejections(store)})
        self.assertEqual(("superseded", "superseded"), (self.on_server(old), self.on_server(new)))

    def test_a_retirement_does_not_wait_on_the_server_for_a_later_edit_of_its_replacement(self) -> None:
        # The retirement was made when the replacement had no change to send; a tag edit
        # of the replacement queued after it lost to a newer one elsewhere, and the server refused the retirement.
        self.connect("a")
        self.connect("b")
        with self.on("a") as store:
            old = self.remember(store, "The build server is build-1.")
            fuller = self.remember(store, "The build server is build-1 and runs Jenkins.")
            connected.sync_now(store)
        self.sync("b")
        with self.on("b") as store:
            with store.transaction():
                store.set_tags(fuller, ["b"], now="2026-12-03T12:00:00Z")
            connected.sync_now(store)
        with self.on("a") as store:
            with store.transaction():
                store.supersede(old, fuller, reason="merged into the fuller one", now="2026-12-02T12:00:00Z")
            with store.transaction():
                store.set_tags(fuller, ["a"], now="2026-12-02T12:30:00Z")
            connected.sync_now(store)
            self.assertEqual([], sync.rejections(store))
        self.assertEqual("superseded", self.on_server(old))

    def test_a_store_from_an_earlier_build_gets_the_current_bookkeeping(self) -> None:
        # A store made by an earlier build of this release has the tables without their
        # newer columns, and the old triggers, which CREATE ... IF NOT EXISTS leaves in place.
        from knowitall2 import store as store_module

        file = self.root / "earlier.db"
        earlier = sqlite3.connect(str(file))
        earlier.executescript("""
            CREATE TABLE change_after (tbl TEXT NOT NULL, key TEXT NOT NULL, seq INTEGER NOT NULL,
                dep_tbl TEXT NOT NULL, dep_key TEXT NOT NULL, dep_seq INTEGER NOT NULL,
                PRIMARY KEY (tbl, key, seq, dep_tbl, dep_key));
            CREATE TABLE change_settled (tbl TEXT NOT NULL, key TEXT NOT NULL, through INTEGER NOT NULL,
                outcome TEXT NOT NULL, at TEXT NOT NULL DEFAULT 'x', PRIMARY KEY (tbl, key, through));
            CREATE TABLE turn_writes (seq INTEGER PRIMARY KEY, turn TEXT NOT NULL, tbl TEXT NOT NULL,
                key TEXT NOT NULL, outcome TEXT);
        """)
        earlier.close()
        # An edge an earlier build queued (before kinds existed), from a memory to the one that replaces it.
        seeded = Store.open(file)
        try:
            for trigger in ("change_after_replacement", "retired_into_noted"):   # as an earlier build had none of these
                seeded.connection.execute(f"DROP TRIGGER {trigger}")
            seeded.connection.execute("ALTER TABLE change_after DROP COLUMN kind")
            seeded.connection.execute("ALTER TABLE change_after DROP COLUMN dep_material")
            memory = Memory(seeded, agent="codex", clock=Clock(NOW))
            queued_old = memory.remember("The relay is relay-1.", project_path=self.plain).record.id
            queued_new = memory.remember("The relay is relay-2.", project_path=self.plain).record.id
            with seeded.transaction():
                seeded.supersede(queued_old, queued_new, reason="replaced", now=NOW)
                seeded.connection.execute("DELETE FROM change_after")
                seeded.connection.execute("INSERT INTO change_after (tbl, key, seq, dep_tbl, dep_key, dep_seq) "
                                          "VALUES ('records', ?, 9, 'records', ?, 8)", (queued_old, queued_new))
        finally:
            seeded.close()
        store = Store.open(file)
        try:
            self.assertEqual("replacement", store.connection.execute(
                "SELECT kind FROM change_after WHERE key = ?", (queued_old,)).fetchone()[0])
            sync.set_tracking(store, True)
            columns = {table: {row[1] for row in store.connection.execute(f"PRAGMA table_info({table})")}
                       for table in ("change_after", "change_settled", "turn_writes")}
            self.assertLessEqual({"dep_material", "kind"}, columns["change_after"])
            self.assertIn("material", columns["change_settled"])
            self.assertIn("material", columns["turn_writes"])
            stored = dict(store.connection.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"))
            for name in store_module._LOCAL_SYNC_TRIGGERS:
                self.assertIn(name, stored)
            old = Memory(store, agent="codex", clock=Clock(NOW)).remember("The proxy is proxy-1.",
                                                                          project_path=self.plain).record.id
            Memory(store, agent="codex", clock=Clock(NOW)).remember("The proxy is proxy-2.", project_path=self.plain,
                                                                    replaces=old)
            kinds = [row[0] for row in store.connection.execute("SELECT kind FROM change_after WHERE key = ?", (old,))]
            self.assertEqual(["replacement"], kinds)
        finally:
            store.close()

    def test_a_receipt_goes_once_both_its_changes_were_taken_in_either_retry_order(self) -> None:
        # Retrying the second prerequisite first left the receipt reading
        # that one's first refusal after both had reached the server.
        self.connect("a")
        real = exchange.screen_row

        def refusing(*keys):
            def screen(table, row, existing):
                if table.name == "records" and row.get("id") in keys:
                    raise sync.SyncError("refused for the test")
                return real(table, row, existing)
            return mock.patch.object(exchange, "screen_row", screen)

        with self.on("a") as store:
            first = self.remember(store, "The build server is build-1.")
            second = self.remember(store, "The mail relay is mx01.")
            connected.sync_now(store)
            sync.capture_turn_writes(store)
            with store.transaction():
                store.set_tags(first, ["ci"], now=NOW)
                store.set_tags(second, ["mail"], now=NOW)
                store.record_review("maintenance:test-receipt", scope_key="maintenance:test", outcome="reviewed",
                                    now=NOW)
            sync.stop_capture(store)
            with refusing(first, second):
                connected.sync_now(store)
            waiting = {item["key"]: item for item in sync.rejections(store)}
            named = waiting["maintenance:test-receipt"]["waits_for"][1]
            other = second if named == first else first
            for key in (other, named):   # the one it does not name first
                sync.resolve_rejection(store, waiting[key]["id"], retry=True)
                connected.sync_now(store)
            self.assertEqual([], sync.rejections(store))
        server = self.server.open()
        try:
            self.assertIsNotNone(sync.read_row(server.connection, sync.table_for("reviews"),
                                               "maintenance:test-receipt"))
        finally:
            server.close()

    def test_a_turns_receipt_waits_for_the_change_it_was_written_with(self) -> None:
        self.connect("a")
        real = exchange.screen_row

        def screen(table, row, existing):
            if table.name == "records" and "build-2" in str(row.get("text")):
                raise sync.SyncError("refused for the test")
            return real(table, row, existing)

        with self.on("a") as store:
            old = self.remember(store, "The build server is build-1.")
            connected.sync_now(store)
            turn = sync.capture_turn_writes(store)
            with store.transaction():   # a review's outcome and its receipt, written together
                new = Memory(store, agent="maintenance", clock=Clock(NOW)).remember(
                    "The build server is build-2.", project_path=self.plain, replaces=old).record.id
                store.record_review("maintenance:test-receipt", scope_key="maintenance:test", outcome="reviewed",
                                    now=NOW)
            sync.stop_capture(store)
            with mock.patch.object(exchange, "screen_row", screen):
                connected.sync_now(store)
            waiting = {item["key"]: item for item in sync.rejections(store)}
            # It waits for a refused change of its transaction: the replacement, or the retirement waiting for it.
            self.assertIn(waiting["maintenance:test-receipt"]["waits_for"], (["records", new], ["records", old]))
            self.assertEqual(3, sync.turn_outcome(store, turn)["refused"])
        server = self.server.open()
        try:
            self.assertIsNone(sync.read_row(server.connection, sync.table_for("reviews"), "maintenance:test-receipt"))
        finally:
            server.close()
        self.assertEqual("active", self.on_server(old))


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
        # Renewing quietly began a new turn after another computer's whole turn.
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
        # An error after maintenance changed the memory (its state not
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
        # Its version came from before the delete and must not bring it back.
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
        # The push alone (no pull) applies the delete, the server's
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


class MixedVersionTests(TwoComputers):
    """A computer that synced with an older version, or with an older server, loses nothing of the newer columns."""

    ASSET = json.dumps({"format": 1, "fields": {"role": "router"}})

    def add_system(self, store: Store) -> None:
        with store.transaction():
            store.upsert_system(system_id="sys-router", name="router", area="network", kind="device", aliases=[],
                                now=NOW)
            store.set_system_asset("sys-router", asset=self.ASSET, asset_from="k-1", now=NOW)

    def server_asset(self) -> str:
        store = self.server.open()
        try:
            return store.connection.execute("SELECT asset FROM systems WHERE id = 'sys-router'").fetchone()[0]
        finally:
            store.close()

    def test_an_upgraded_computer_fetches_what_its_older_version_skipped_and_never_sends_it_empty(self) -> None:
        self.connect("a")
        self.connect("b")
        with self.on("a") as store:
            self.add_system(store)
            connected.sync_now(store)
        with self.on("b") as store:
            connected.sync_now(store)
            # As an older version left it: the row pulled without the column it had nowhere to keep, the cursor
            # past it, and not yet fetched under this version.
            store.set_meta(sync.APPLYING_KEY, "1")
            store.connection.execute("UPDATE systems SET asset = '', asset_from = NULL WHERE id = 'sys-router'")
            store.connection.execute("DELETE FROM meta WHERE key IN (?, ?)",
                                     (sync.APPLYING_KEY, sync.FETCHED_SCHEMA_KEY))
            store.connection.commit()
            with store.transaction():   # then an unrelated change of the same system here
                store.set_system_aliases("sys-router", aliases=["edge router"], now="2026-10-02T12:00:00Z")
            [operation] = [item for item in sync.pending_operations(store) if item["table"] == "systems"]
            self.assertNotIn("asset", operation["row"])   # the empty value is not sent
            connected.sync_now(store)
            self.assertEqual(self.ASSET, store.connection.execute(
                "SELECT asset FROM systems WHERE id = 'sys-router'").fetchone()[0])
            self.assertEqual(["edge router"], json.loads(store.connection.execute(
                "SELECT aliases FROM systems WHERE id = 'sys-router'").fetchone()[0]))
        self.assertEqual(self.ASSET, self.server_asset())

    def test_an_upgraded_computer_fetches_from_the_start_once(self) -> None:
        self.connect("a")
        with self.on("a") as store:
            self.remember(store, "The router is at 192.0.2.1.")
            connected.sync_now(store)
            self.assertFalse(sync.refetch_after_upgrade(store))   # connected under this version
            store.connection.execute("DELETE FROM meta WHERE key = ?", (sync.FETCHED_SCHEMA_KEY,))
            store.connection.commit()
            self.assertTrue(sync.refetch_after_upgrade(store))
            self.assertEqual("0", store.get_meta(sync.CURSOR_KEY))
            self.assertFalse(sync.refetch_after_upgrade(store))

    @contextmanager
    def older_server(self):
        """The server as a version without the asset columns: it neither shares nor returns them."""

        def strip(value):
            if isinstance(value, dict):
                return {key: strip(item) for key, item in value.items() if key not in ("asset", "asset_from")}
            if isinstance(value, list):   # also its list of the columns it shares
                return [strip(item) for item in value if item not in ("asset", "asset_from")]
            return value

        hello, changes, push = RemoteClient.hello, RemoteClient.changes, RemoteClient.push
        with mock.patch.object(RemoteClient, "hello", lambda client: strip(hello(client))),                 mock.patch.object(RemoteClient, "changes", lambda client, *a, **k: strip(changes(client, *a, **k))),                 mock.patch.object(RemoteClient, "push", lambda client, operations: strip(push(client, operations))):
            yield

    def test_an_asset_sent_while_the_server_was_older_survives_a_newer_edit_elsewhere(self) -> None:
        self.connect("a")
        self.connect("b")
        with self.older_server():
            with self.on("a") as store:
                self.add_system(store)
                connected.sync_now(store)
            with self.on("b") as store:
                connected.sync_now(store)
                with store.transaction():
                    store.set_system_aliases("sys-router", aliases=["edge router"], now="2026-10-02T12:00:00Z")
                connected.sync_now(store)
        self.assertEqual("", self.server_asset())   # the older server never had it
        with self.on("a") as store:   # the server is updated: the asset goes up, the newer aliases come down
            connected.sync_now(store)
            row = store.connection.execute("SELECT asset, aliases FROM systems WHERE id = 'sys-router'").fetchone()
            self.assertEqual((self.ASSET, ["edge router"]), (row[0], json.loads(row[1])))
            self.assertEqual([], sync.pending_operations(store))
        self.assertEqual(self.ASSET, self.server_asset())
        with self.on("b") as store:
            connected.sync_now(store)
            self.assertEqual(self.ASSET, store.connection.execute(
                "SELECT asset FROM systems WHERE id = 'sys-router'").fetchone()[0])

    def test_rows_sent_to_an_older_server_go_again_when_it_shares_the_new_columns(self) -> None:
        self.connect("a")
        with self.on("a") as store:
            self.add_system(store)
            connected.sync_now(store)
            self.assertEqual([], [item for item in sync.pending_operations(store) if item["table"] == "systems"])
            hello = connected.client_for(connected.load(), None).hello()["columns"]
            older = {**hello, "systems": [column for column in hello["systems"] if not column.startswith("asset")]}
            store.connection.execute("DELETE FROM meta WHERE key = ?", (sync.SERVER_COLUMNS_KEY,))
            store.connection.commit()
            self.assertEqual(0, sync.resend_for_new_server_columns(store, older))   # first seen: nothing to do
            self.assertEqual(0, sync.resend_for_new_server_columns(store, older))
            self.assertEqual(1, sync.resend_for_new_server_columns(store, hello))   # the server was updated
            self.assertEqual(["sys-router"], [item["key"] for item in sync.pending_operations(store)
                                              if item["table"] == "systems"])
            connected.sync_now(store)
            self.assertEqual([], sync.pending_operations(store))
        self.assertEqual(self.ASSET, self.server_asset())


if __name__ == "__main__":
    unittest.main()
