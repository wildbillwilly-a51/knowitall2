"""The KnowItAll2 server: change tracking, connections, the exchange, backups, and the web service."""

import http.client
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import token_urlsafe
from unittest import mock

from _support import Clock, make_repository

from knowitall2 import cli, sync
from knowitall2.memory import Memory
from knowitall2.remote import RemoteClient, RemoteError
from knowitall2.server import accounts, backups, exchange, open_store
from knowitall2.server.web import JOIN_FAILURES_PER_ADDRESS, JOIN_WINDOW_SECONDS, KnowItAll2Server, Throttle
from knowitall2.store import SYNCED_TABLES, Store

NOW = "2026-10-01T12:00:00Z"
# Split so repository secret scanners do not flag this file.
FAKE_TOKEN = "gl" + "pat-" + "a1B2c3D4e5F6g7H8i9J0k1L2"


def computer(folder: Path, name: str) -> Store:
    """A computer's own database, tracking its changes as a connected computer does."""

    store = Store.open(folder / f"{name}.db")
    sync.set_tracking(store, True)
    return store


def changed(store: Store) -> list[tuple[str, str, str]]:
    return [tuple(row) for row in store.connection.execute("SELECT tbl, key, op FROM changes ORDER BY seq")]


class TemporaryFolder(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)  # first in, so it runs after every other cleanup
        self.root = Path(self.temporary.name)
        self.plain = self.root / "plain"  # not a repository: memories go to the global scope
        self.plain.mkdir()

    def computer(self, name: str) -> Store:
        store = computer(self.root, name)
        self.addCleanup(store.close)
        return store

    def remember(self, store: Store, text: str, **options) -> str:
        memory = Memory(store, agent="codex", clock=Clock(options.pop("now", NOW)))
        return memory.remember(text, project_path=self.plain, **options).record.id


class ChangeTrackingTests(TemporaryFolder):
    def test_a_local_database_notes_nothing(self) -> None:
        store = Store.open(self.root / "local.db")
        self.addCleanup(store.close)
        self.remember(store, "The build server is build-1.")
        self.assertEqual(changed(store), [])

    def test_saves_are_noted_but_use_counts_are_not(self) -> None:
        store = self.computer("a")
        record_id = self.remember(store, "The build server is build-1.")
        self.assertEqual(changed(store), [("records", record_id, "upsert")])
        Memory(store, agent="codex").recall("build server", project_path=self.plain)
        self.assertEqual(store.connection.execute("SELECT recall_count FROM records").fetchone()[0], 1)
        self.assertEqual(len(changed(store)), 1)
        Memory(store, agent="codex").forget(record_id, reason="moved")
        self.assertEqual(len(changed(store)), 2)

    def test_changes_from_the_server_are_not_noted_as_this_computers(self) -> None:
        source = self.computer("a")
        self.remember(source, "The build server is build-1.")
        operations = sync.pending_operations(source)
        target = self.computer("b")
        rows = [{"table": item["table"], "key": item["key"], "op": item["op"], "row": item["row"]}
                for item in operations]
        sync.apply_pulled(target, rows, cursor=7)
        self.assertEqual(changed(target), [])
        self.assertEqual(target.get_meta(sync.CURSOR_KEY), "7")
        self.assertIn("build-1", Memory(target).recall("build server", project_path=self.plain))

    def test_pending_operations_send_each_row_once_and_forget_what_was_accepted(self) -> None:
        store = self.computer("a")
        record_id = self.remember(store, "The build server is build-1.")
        Memory(store, agent="codex").forget(record_id)
        operations = sync.pending_operations(store)
        self.assertEqual([(item["table"], item["key"]) for item in operations], [("records", record_id)])
        self.assertEqual(operations[0]["row"]["status"], "retired")
        sync.acknowledge(store, operations)
        self.assertEqual(changed(store), [])


class AccountTests(TemporaryFolder):
    def setUp(self) -> None:
        super().setUp()
        self.store = open_store(self.root / "server.db")

    def tearDown(self) -> None:
        self.store.close()
        super().tearDown()

    def test_a_join_code_works_once_and_gives_a_working_key(self) -> None:
        code = accounts.new_join_code(self.store, "Workstation - Codex", now=NOW)
        self.assertRegex(code["code"], r"^[A-Z2-9]{4}(-[A-Z2-9]{4}){3}$")
        key, connection = accounts.redeem(self.store, code["code"].lower().replace("-", " "), agent="codex",
                                          computer="desk", version="0.8.0", now=NOW)
        self.assertEqual(connection["name"], "Workstation - Codex")
        self.assertEqual(accounts.authenticate(self.store, key, now=NOW)["id"], connection["id"])
        with self.assertRaises(accounts.AccountError):
            accounts.redeem(self.store, code["code"], agent="codex", computer="desk", version="0.8.0", now=NOW)

    def test_expired_and_cancelled_codes_do_not_work(self) -> None:
        old = accounts.new_join_code(self.store, "Laptop - Claude Code", now=NOW)
        with self.assertRaises(accounts.AccountError):
            accounts.redeem(self.store, old["code"], agent=None, computer=None, version=None,
                            now="2026-10-01T12:15:00Z")
        cancelled = accounts.new_join_code(self.store, "Laptop - Codex", now=NOW)
        self.assertEqual([item["id"] for item in accounts.waiting_codes(self.store, now=NOW)],
                         [old["id"], cancelled["id"]])
        self.assertTrue(accounts.cancel_code(self.store, cancelled["id"], now=NOW))
        with self.assertRaises(accounts.AccountError):
            accounts.redeem(self.store, cancelled["code"], agent=None, computer=None, version=None, now=NOW)

    def test_a_removed_agents_key_stops_working(self) -> None:
        code = accounts.new_join_code(self.store, "Laptop - Codex", now=NOW)
        key, connection = accounts.redeem(self.store, code["code"], agent="codex", computer=None, version=None,
                                          now=NOW)
        self.assertTrue(exchange.take_lease(self.store, "maintenance", connection["id"], seconds=3600, now=NOW)["granted"])
        self.assertTrue(accounts.remove(self.store, connection["id"], now=NOW))
        self.assertIsNone(accounts.authenticate(self.store, key, now=NOW))
        self.assertEqual(accounts.connections(self.store), [])
        # Its turn goes with it (review 2026-10-04, S-5): another computer need not wait out the hour.
        self.assertTrue(exchange.take_lease(self.store, "maintenance", "c-other", seconds=600, now=NOW)["granted"])

    def test_the_server_keeps_neither_codes_nor_keys(self) -> None:
        code = accounts.new_join_code(self.store, "Laptop - Codex", now=NOW)
        key, _ = accounts.redeem(self.store, code["code"], agent="codex", computer=None, version=None, now=NOW)
        self.store.close()
        raw = (self.root / "server.db").read_bytes()
        for path in self.root.glob("server.db-*"):
            raw += path.read_bytes()
        self.store = open_store(self.root / "server.db")
        self.assertNotIn(key.encode(), raw)
        self.assertNotIn(code["code"].replace("-", "").encode(), raw)

    def test_checking_in_is_written_at_most_once_a_minute(self) -> None:
        code = accounts.new_join_code(self.store, "Laptop - Codex", now=NOW)
        key, _ = accounts.redeem(self.store, code["code"], agent="codex", computer="desk", version="0.8.0", now=NOW)
        self.assertEqual(accounts.authenticate(self.store, key, now="2026-10-01T12:00:30Z")["last_seen_at"], NOW)
        later = accounts.authenticate(self.store, key, now="2026-10-01T12:01:00Z", version="0.8.1")
        self.assertEqual((later["last_seen_at"], later["version"]), ("2026-10-01T12:01:00Z", "0.8.1"))


class ExchangeTests(TemporaryFolder):
    def setUp(self) -> None:
        super().setUp()
        self.server = open_store(self.root / "server.db")
        self.a = computer(self.root, "a")
        self.b = computer(self.root, "b")

    def tearDown(self) -> None:
        for store in (self.server, self.a, self.b):
            store.close()
        super().tearDown()

    def send(self, store: Store, connection: str, operations=None, now: str = NOW) -> list[dict]:
        operations = sync.pending_operations(store) if operations is None else operations
        answers = exchange.apply_operations(self.server, connection, operations, now=now)
        sync.acknowledge(store, [item for item, answer in zip(operations, answers) if answer["result"] != "rejected"])
        return answers

    def test_accepted_changes_reach_another_computer(self) -> None:
        record_id = self.remember(self.a, "The build server is build-1.")
        self.assertEqual([answer["result"] for answer in self.send(self.a, "c-a")], ["applied"])
        found = sync.changes_since(self.server, 0)
        self.assertEqual([(item["table"], item["key"]) for item in found["changes"]], [("records", record_id)])
        self.assertEqual((found["next"], found["more"]), (found["latest"], False))
        sync.apply_pulled(self.b, found["changes"], cursor=found["next"])
        self.assertIn("build-1", Memory(self.b).recall("build server", project_path=self.plain))
        self.assertEqual(sync.changes_since(self.server, found["next"])["changes"], [])

    def test_memories_rejoined_when_a_repository_gains_a_remote_follow_on_every_computer(self) -> None:
        folder = make_repository(self.root / "gamma")
        memory = Memory(self.a, agent="codex", clock=Clock(NOW))
        saved = memory.remember("Gamma builds with make dist.", scope="project", project_path=folder).record.id
        self.send(self.a, "c-a")
        sync.apply_pulled(self.b, sync.changes_since(self.server, 0)["changes"])
        (folder / ".git" / "config").write_text(
            '[remote "origin"]\n\turl = https://gitlab.example.com/team/gamma.git\n', encoding="utf-8")

        project = Memory(self.a, agent="codex", clock=Clock("2026-10-02T12:00:00Z")).project_for(folder)
        self.assertEqual([("projects", project.id, "upsert"), ("records", saved, "upsert")], changed(self.a))
        self.assertEqual({"applied"}, {answer["result"] for answer in self.send(self.a, "c-a")})
        on_server = sync.read_row(self.server.connection, sync.table_for("records"), saved)
        self.assertEqual(project.id, on_server["project_id"])
        sync.apply_pulled(self.b, sync.changes_since(self.server, 0)["changes"])
        self.assertEqual(project.id, self.b.get(saved).project_id)
        self.assertIn(saved, Memory(self.b).recall("make dist", project_path=folder, scope="project"))

    def test_changes_come_in_pages_with_each_row_once(self) -> None:
        for number in range(5):
            self.remember(self.a, f"Service number {number} listens on port 80{number}.")
        self.send(self.a, "c-a")
        first = sync.changes_since(self.server, 0, limit=3)
        self.assertEqual((len(first["changes"]), first["more"]), (3, True))
        rest = sync.changes_since(self.server, first["next"], limit=3)
        self.assertEqual((len(rest["changes"]), rest["more"]), (2, False))

    def test_the_same_memory_from_two_computers_stays_one_memory(self) -> None:
        first = self.remember(self.a, "The build server is build-1.")
        second = self.remember(self.b, "The build server is build-1.")
        self.send(self.a, "c-a")
        answers = self.send(self.b, "c-b")
        self.assertEqual((answers[0]["result"], answers[0]["kept"]), ("duplicate", first))
        self.assertEqual(answers[0]["row"]["status"], "superseded")
        row = sync.read_row(self.server.connection, sync.table_for("records"), second)
        self.assertEqual((row["status"], row["superseded_by"]), ("superseded", first))

    def test_a_copy_from_another_computer_dates_the_memory_only_by_evidence_as_strong(self) -> None:
        # F3: folding a copy observes nothing; its own confirmation counts only when it is as strong as the label.
        records = sync.table_for("records")
        kept = self.remember(self.a, "The build server is build-1.", source="observed")
        self.send(self.a, "c-a")
        later = "2026-10-03T12:00:00Z"
        self.remember(self.b, "The build server is build-1.", tags=["ci"], now=later)   # an inference, with a tag
        self.send(self.b, "c-b", now=later)
        row = sync.read_row(self.server.connection, records, kept)
        self.assertEqual(("observed", NOW, json.dumps(["ci"])), (row["verification"], row["confirmed_at"], row["tags"]))
        c = self.computer("c")
        self.remember(c, "The build server is build-1.", source="observed", now=later)   # observed again
        self.send(c, "c-c", now="2026-10-04T12:00:00Z")
        self.assertEqual(later, sync.read_row(self.server.connection, records, kept)["confirmed_at"])
        d = self.computer("d")
        guess = self.remember(d, "The mail relay is mx01.")
        self.send(d, "c-d")
        e = self.computer("e")
        self.remember(e, "The mail relay is mx01.", source="observed", now="2026-10-09T12:00:00Z")   # a clock ahead
        self.send(e, "c-e", now=later)
        row = sync.read_row(self.server.connection, records, guess)
        self.assertEqual(("observed", later), (row["verification"], row["confirmed_at"]))

    def test_a_weaker_version_of_the_same_memory_keeps_the_servers_confirmation(self) -> None:
        # F3: an older computer that still dates a weaker repeat sends its own date with the label it cannot lower.
        records = sync.table_for("records")
        record_id = self.remember(self.a, "The build server is build-1.", source="observed")
        [sent] = self.send(self.a, "c-a")
        row = sync.read_row(self.server.connection, records, record_id)
        weaker = {**row, "verification": "unverified", "confirmed_at": "2026-10-03T12:00:00Z",
                  "updated_at": "2026-10-03T12:00:00Z", "tags": json.dumps(["ci"])}
        exchange.apply_operations(self.server, "c-b", [
            {"op_id": "weaker", "table": "records", "key": record_id, "op": "upsert", "row": weaker,
             "base": sent["seq"]}], now="2026-10-03T12:00:00Z")
        row = sync.read_row(self.server.connection, records, record_id)
        self.assertEqual(("observed", NOW, json.dumps(["ci"])), (row["verification"], row["confirmed_at"], row["tags"]))

    def versions(self, text: str):
        records = sync.table_for("records")
        record_id = self.remember(self.a, text, source="observed")
        [sent] = self.send(self.a, "c-a")
        return records, record_id, sent, sync.read_row(self.server.connection, records, record_id)

    def deliver(self, record_id: str, sent: dict, changes, order: str) -> None:
        for number, (connection_id, version, at) in enumerate(changes):
            exchange.apply_operations(self.server, connection_id, [
                {"op_id": f"{order}-{number}", "table": "records", "key": record_id, "op": "upsert",
                 "row": version, "base": sent["seq"]}], now=at)

    def test_a_confirmation_survives_an_edit_of_something_else_made_without_it_in_either_order(self) -> None:
        # One computer observed it again, another added a tag without having seen that; the
        # tag and the confirmation both stand, whichever arrives first.
        for order in ("confirmation first", "edit first"):
            with self.subTest(order):
                records, record_id, sent, row = self.versions(f"The alpha mirror is mirror-1 ({order}).")
                confirmed = {**row, "confirmed_at": "2026-10-07T12:00:00Z", "updated_at": "2026-10-07T12:00:00Z"}
                tagged = {**row, "tags": json.dumps(["mirror"]), "updated_at": "2026-10-08T12:00:00Z"}
                changes = [("c-a", confirmed, "2026-10-07T12:00:00Z"), ("c-b", tagged, "2026-10-08T12:00:00Z")]
                self.deliver(record_id, sent, changes if order == "confirmation first" else changes[::-1], order)
                kept = sync.read_row(self.server.connection, records, record_id)
                self.assertEqual(("2026-10-07T12:00:00Z", json.dumps(["mirror"])), (kept["confirmed_at"], kept["tags"]))

    def test_the_latest_edit_of_the_rest_still_wins_after_a_confirmation_is_merged_in_any_order(self) -> None:
        # Writing the merged evidence into the kept version must not make its
        # other columns win over a later edit of them.
        from itertools import permutations

        for order in permutations(("confirmed", "tagged", "retagged")):
            with self.subTest(order):
                records, record_id, sent, row = self.versions(f"The alpha cache is cache-1 ({'-'.join(order)}).")
                versions = {
                    "confirmed": ("c-a", {**row, "confirmed_at": "2026-10-02T12:00:00Z",
                                          "updated_at": "2026-10-02T12:00:00Z"}),
                    "tagged": ("c-b", {**row, "tags": json.dumps(["b"]), "updated_at": "2026-10-03T12:00:00Z"}),
                    "retagged": ("c-c", {**row, "tags": json.dumps(["c"]), "updated_at": "2026-10-04T12:00:00Z"}),
                }
                self.deliver(record_id, sent, [(*versions[name], f"2026-10-0{5 + number}T12:00:00Z")
                                               for number, name in enumerate(order)], "-".join(order))
                kept = sync.read_row(self.server.connection, records, record_id)
                self.assertEqual(("2026-10-02T12:00:00Z", json.dumps(["c"])), (kept["confirmed_at"], kept["tags"]))

    def test_merged_evidence_keeps_the_arrival_time_that_caps_a_versions_clock(self) -> None:
        # B's tags stamped 12:20 arrive at 12:00 and count as 12:05; A's confirmation
        # merged in at 12:10 must not make them count as 12:15 against C's tags of 12:08.
        records, record_id, sent, row = self.versions("The alpha proxy is proxy-1.")
        tagged = {**row, "tags": json.dumps(["b"]), "updated_at": "2026-10-02T12:20:00Z"}
        confirmed = {**row, "confirmed_at": "2026-10-02T11:59:00Z", "updated_at": "2026-10-02T11:59:00Z"}
        retagged = {**row, "tags": json.dumps(["c"]), "updated_at": "2026-10-02T12:08:00Z"}
        self.deliver(record_id, sent, [("c-b", tagged, "2026-10-02T12:00:00Z"),
                                       ("c-a", confirmed, "2026-10-02T12:10:00Z"),
                                       ("c-c", retagged, "2026-10-02T12:12:00Z")], "skew")
        kept = sync.read_row(self.server.connection, records, record_id)
        self.assertEqual(("2026-10-02T11:59:00Z", json.dumps(["c"])), (kept["confirmed_at"], kept["tags"]))

    def test_a_copy_folded_in_with_only_evidence_does_not_win_over_a_later_edit_in_either_order(self) -> None:
        # The fold took the copy's later evidence and stamped the kept memory now, so a
        # tag edit made before it arrived lost.
        for order in ("copy first", "edit first"):
            with self.subTest(order):
                records, record_id, sent, row = self.versions(f"The alpha registry is reg-1 ({order}).")
                tagged = {**row, "tags": json.dumps(["ci"]), "updated_at": "2026-10-04T12:00:00Z"}
                copy = self.computer(f"copy-{order}")
                self.remember(copy, f"The alpha registry is reg-1 ({order}).", source="observed",
                              now="2026-10-02T12:00:00Z")
                steps = [("copy", "2026-10-06T12:00:00Z"), ("edit", "2026-10-07T12:00:00Z")]
                for name, at in (steps if order == "copy first" else steps[::-1]):
                    if name == "copy":
                        exchange.apply_operations(self.server, f"c-{order}", sync.pending_operations(copy), now=at)
                    else:
                        self.deliver(record_id, sent, [("c-b", tagged, at)], order)
                kept = sync.read_row(self.server.connection, records, record_id)
                self.assertEqual(("2026-10-02T12:00:00Z", json.dumps(["ci"])), (kept["confirmed_at"], kept["tags"]))

    def test_the_users_rule_folded_in_keeps_its_authority_and_its_own_date(self) -> None:
        # An undated rule folded into an inferred note became an unverified rule.
        records = sync.table_for("records")
        note = self.remember(self.a, "Always tag releases.", kind="note")
        self.send(self.a, "c-a")
        b_store = Store.open(self.root / "b-rule.db")
        self.addCleanup(b_store.close)
        sync.set_tracking(b_store, True)
        from knowitall2.importer import import_file

        path = self.root / "rules.jsonl"
        path.write_text(json.dumps({"text": "Always tag releases.", "kind": "rule", "source": "user"}) + "\n",
                        encoding="utf-8")
        import_file(Memory(b_store, agent="import:test", clock=Clock("2026-12-02T12:00:00Z")), path, dry_run=False)
        exchange.apply_operations(self.server, "c-b", sync.pending_operations(b_store), now="2026-12-02T12:00:00Z")
        kept = sync.read_row(self.server.connection, records, note)
        self.assertEqual(("rule", "user_stated", "user", None),
                         (kept["kind"], kept["verification"], kept["source_kind"], kept["confirmed_at"]))

    def test_a_kept_arrival_time_holds_for_a_later_change_in_the_same_batch(self) -> None:
        # The arrival time was restored only after the batch was decided.
        records, record_id, sent, row = self.versions("The alpha gateway is gw-1.")
        tagged = {**row, "tags": json.dumps(["b"]), "updated_at": "2026-10-02T12:20:00Z"}
        exchange.apply_operations(self.server, "c-b", [{"op_id": "b-tags", "table": "records", "key": record_id,
                                                        "op": "upsert", "row": tagged, "base": sent["seq"]}],
                                  now="2026-10-02T12:00:00Z")
        confirmed = {**row, "confirmed_at": "2026-10-02T11:59:00Z", "updated_at": "2026-10-02T11:59:00Z"}
        retagged = {**row, "tags": json.dumps(["c"]), "updated_at": "2026-10-02T12:08:00Z"}
        exchange.apply_operations(self.server, "c-c", [
            {"op_id": "c-confirm", "table": "records", "key": record_id, "op": "upsert", "row": confirmed,
             "base": sent["seq"]},
            {"op_id": "c-retag", "table": "records", "key": record_id, "op": "upsert", "row": retagged,
             "base": sent["seq"]}], now="2026-10-02T12:10:00Z")
        kept = sync.read_row(self.server.connection, records, record_id)
        self.assertEqual(("2026-10-02T11:59:00Z", json.dumps(["c"])), (kept["confirmed_at"], kept["tags"]))

    def test_an_undated_import_on_two_computers_is_no_confirmation(self) -> None:
        # The same undated archive imported on another computer later, before that
        # computer had the first copy, is folded on the server without dating the memory.
        from knowitall2.importer import import_file

        path = self.root / "archive.jsonl"
        path.write_text(json.dumps({"text": "The archive host is arch01.", "source": "observed"}) + "\n",
                        encoding="utf-8")
        import_file(Memory(self.a, agent="import:test", clock=Clock(NOW)), path, dry_run=False)
        self.send(self.a, "c-a")
        import_file(Memory(self.b, agent="import:test", clock=Clock("2026-12-02T12:00:00Z")), path, dry_run=False)
        [answer] = self.send(self.b, "c-b", now="2026-12-02T12:00:00Z")
        self.assertEqual("duplicate", answer["result"])
        kept = sync.read_row(self.server.connection, sync.table_for("records"), answer["kept"])
        self.assertEqual((NOW, None), (kept["created_at"], kept["confirmed_at"]))

    def test_an_expired_status_does_not_come_back_on_a_weaker_label_with_a_later_date(self) -> None:
        # The expiry weighed observed evidence of Sep 20; an unverified version of
        # Oct 7 sent without it is not later evidence.
        from knowitall2.learning.maintenance import STATUS_EXPIRY_REASON

        for order in ("expiry first", "edit first"):
            with self.subTest(order):
                records = sync.table_for("records")
                record_id = self.remember(self.a, f"The beta build is temporarily red ({order}).",
                                          now="2026-10-07T12:00:00Z")
                [sent] = self.send(self.a, "c-a", now="2026-10-07T12:00:00Z")
                row = sync.read_row(self.server.connection, records, record_id)
                raised = {**row, "verification": "observed", "confirmed_at": "2026-09-20T12:00:00Z",
                          "updated_at": "2026-10-08T12:00:00Z"}
                [answer] = exchange.apply_operations(self.server, "c-a", [
                    {"op_id": f"raise-{order}", "table": "records", "key": record_id, "op": "upsert", "row": raised,
                     "base": sent["seq"]}], now="2026-10-08T12:00:00Z")
                expired = {**raised, "status": "retired", "retired_reason": STATUS_EXPIRY_REASON,
                           "updated_at": "2026-10-09T12:00:00Z"}
                tagged = {**row, "tags": json.dumps(["ci"]), "updated_at": "2026-10-10T12:00:00Z"}
                changes = [("c-a", expired, answer["seq"]), ("c-b", tagged, sent["seq"])]
                for number, (connection_id, version, base) in enumerate(
                        changes if order == "expiry first" else changes[::-1]):
                    exchange.apply_operations(self.server, connection_id, [
                        {"op_id": f"{order}-{number}", "table": "records", "key": record_id, "op": "upsert",
                         "row": version, "base": base}], now=f"2026-10-1{number}T12:00:00Z")
                self.assertEqual("retired", sync.read_row(self.server.connection, records, record_id)["status"])

    def test_an_expired_status_comes_back_only_on_later_evidence_in_either_order(self) -> None:
        from knowitall2.learning.maintenance import STATUS_EXPIRY_REASON

        for order in ("expiry first", "edit first"):
            with self.subTest(order):
                records, record_id, sent, row = self.versions(f"The alpha build is temporarily red ({order}).")
                expired = {**row, "status": "retired", "retired_reason": STATUS_EXPIRY_REASON,
                           "updated_at": "2026-10-09T12:00:00Z"}
                tagged = {**row, "tags": json.dumps(["ci"]), "updated_at": "2026-10-10T12:00:00Z"}
                changes = [("c-a", expired, "2026-10-09T12:00:00Z"), ("c-b", tagged, "2026-10-10T12:00:00Z")]
                self.deliver(record_id, sent, changes if order == "expiry first" else changes[::-1], order)
                self.assertEqual("retired", sync.read_row(self.server.connection, records, record_id)["status"])

    def test_the_users_rule_from_two_computers_keeps_the_later_confirmation_in_either_order(self) -> None:
        records = sync.table_for("records")
        for order in ("later first", "earlier first"):
            with self.subTest(order):
                server = open_store(self.root / f"{order}.db")
                self.addCleanup(server.close)
                text = f"Always sign release tags ({order})."
                later, earlier = self.computer(f"{order}-later"), self.computer(f"{order}-earlier")
                ids = {"later": self.remember(later, text, kind="rule", source="user", now="2026-10-03T12:00:00Z"),
                       "earlier": self.remember(earlier, text, kind="rule", source="user", now=NOW)}
                stores = [("later", later), ("earlier", earlier)]
                for name, store in (stores if order == "later first" else stores[::-1]):
                    exchange.apply_operations(server, f"c-{name}", sync.pending_operations(store),
                                              now="2026-10-04T12:00:00Z")
                kept = next(row for row in (sync.read_row(server.connection, records, key) for key in ids.values())
                            if row["status"] == "active")
                self.assertEqual("2026-10-03T12:00:00Z", kept["confirmed_at"])

    def test_a_replacement_waits_for_its_replacement_only_for_a_computer_that_asks(self) -> None:
        # F8: a computer that sends "transitions" has a memory marked replaced by a missing one sent again later;
        # an older computer's request is taken as before.
        records = sync.table_for("records")
        for transitions in (True, False):
            with self.subTest(transitions=transitions):
                record_id = self.remember(self.a, f"The proxy is proxy-1 ({transitions}).")
                [sent] = self.send(self.a, "c-a")
                row = sync.read_row(self.server.connection, records, record_id)
                retired = {**row, "status": "superseded", "superseded_by": "k-missing0001",
                           "updated_at": "2026-10-02T12:00:00Z"}
                [answer] = exchange.apply_operations(self.server, "c-a", [
                    {"op_id": f"retire-{transitions}", "table": "records", "key": record_id, "op": "upsert",
                     "row": retired, "base": sent["seq"]}], now="2026-10-02T12:00:00Z", parents=True,
                    transitions=transitions)
                if transitions:
                    self.assertEqual(("rejected", "missing_successor", True),
                                     (answer["result"], answer.get("code"), answer.get("retry")))
                    self.assertEqual("active", sync.read_row(self.server.connection, records, record_id)["status"])
                else:
                    self.assertEqual("applied", answer["result"])

    def test_a_replacement_after_a_change_the_server_did_not_take_is_refused(self) -> None:
        records = sync.table_for("records")
        old = self.remember(self.a, "The cache is cache-1.")
        fuller = self.remember(self.a, "The cache is cache-1 on port 6379.")
        answers = self.send(self.a, "c-a")
        rows = {key: sync.read_row(self.server.connection, records, key) for key in (old, fuller)}
        seq = {answer_key: answer["seq"] for answer_key, answer in zip((old, fuller), answers)}
        newer = {**rows[fuller], "tags": json.dumps(["b"]), "updated_at": "2026-10-03T12:00:00Z"}
        exchange.apply_operations(self.server, "c-b", [{"op_id": "b-newer", "table": "records", "key": fuller,
                                                        "op": "upsert", "row": newer, "base": seq[fuller]}],
                                  now="2026-10-03T12:00:00Z")
        stale = {**rows[fuller], "tags": json.dumps(["a"]), "updated_at": "2026-10-02T12:00:00Z"}
        retired = {**rows[old], "status": "superseded", "superseded_by": fuller, "updated_at": "2026-10-02T12:00:00Z"}
        stale_answer, retired_answer = exchange.apply_operations(self.server, "c-a", [
            {"op_id": "a-stale", "table": "records", "key": fuller, "op": "upsert", "row": stale, "base": seq[fuller]},
            {"op_id": "a-retire", "table": "records", "key": old, "op": "upsert", "row": retired, "base": seq[old],
             "after": "a-stale"}], now="2026-10-04T12:00:00Z", parents=True, transitions=True)
        self.assertEqual(("kept_newer", "rejected"), (stale_answer["result"], retired_answer["result"]))
        self.assertFalse(retired_answer.get("retry"))
        self.assertEqual("active", sync.read_row(self.server.connection, records, old)["status"])

    def test_a_loop_of_replacements_is_refused_for_every_computer(self) -> None:
        records = sync.table_for("records")
        first = self.remember(self.a, "The mail relay is mx01.")
        second = self.remember(self.a, "The mail relay is mx02.")
        answers = self.send(self.a, "c-a")
        rows = {key: sync.read_row(self.server.connection, records, key) for key in (first, second)}
        seq = dict(zip((first, second), (answer["seq"] for answer in answers)))
        crossed = [(first, second, "c-a"), (second, first, "c-b")]
        results = []
        for number, (key, successor, connection_id) in enumerate(crossed):
            retired = {**rows[key], "status": "superseded", "superseded_by": successor,
                       "updated_at": f"2026-10-0{2 + number}T12:00:00Z"}
            [answer] = exchange.apply_operations(self.server, connection_id, [
                {"op_id": f"loop-{number}", "table": "records", "key": key, "op": "upsert", "row": retired,
                 "base": seq[key]}], now=f"2026-10-0{2 + number}T12:00:00Z")
            results.append(answer["result"])
        self.assertEqual(["applied", "rejected"], results)
        self.assertEqual("active", sync.read_row(self.server.connection, records, second)["status"])

    def test_a_replacement_whose_successor_changed_on_the_server_since_is_refused(self) -> None:
        # Another computer moved the replacement before the retirement arrived.
        records = sync.table_for("records")
        old = self.remember(self.a, "The cache is cache-1.")
        new = self.remember(self.a, "The cache is cache-2.")
        answers = self.send(self.a, "c-a")
        seq = dict(zip((old, new), (answer["seq"] for answer in answers)))
        rows = {key: sync.read_row(self.server.connection, records, key) for key in (old, new)}
        said = [rows[new][column] for column in ("text", "kind", "scope", "project_id")]
        exchange.apply_operations(self.server, "c-b", [
            {"op_id": "move", "table": "records", "key": new, "op": "upsert", "base": seq[new],
             "row": {**rows[new], "text": "The cache is cache-2 in the other project.",
                     "updated_at": "2026-10-02T12:00:00Z"}}], now="2026-10-02T12:00:00Z")
        [answer] = exchange.apply_operations(self.server, "c-a", [
            {"op_id": "retire", "table": "records", "key": old, "op": "upsert", "base": seq[old],
             "successor_content": said,
             "row": {**rows[old], "status": "superseded", "superseded_by": new,
                     "updated_at": "2026-10-03T12:00:00Z"}}], now="2026-10-03T12:00:00Z", parents=True,
            transitions=True)
        self.assertEqual("rejected", answer["result"])
        self.assertEqual("active", sync.read_row(self.server.connection, records, old)["status"])

    def test_a_replacement_into_a_chain_whose_end_moved_to_another_project_is_refused(self) -> None:
        # B was replaced by C, and C moved to project Q, before A -> B arrived.
        records = sync.table_for("records")
        here = make_repository(self.root / "p-repo", "https://git.example.com/team/p.git")
        there = make_repository(self.root / "q-repo", "https://git.example.com/team/q.git")
        memory = Memory(self.a, agent="codex", clock=Clock(NOW))
        old, middle, end = (memory.remember(text, scope="project", project_path=here).record.id
                            for text in ("The cache is cache-1.", "The cache is cache-2.", "The cache is cache-3."))
        elsewhere = memory.remember("The queue is queue-1.", scope="project", project_path=there).record
        self.send(self.a, "c-a")
        rows = {key: sync.read_row(self.server.connection, records, key) for key in (old, middle, end)}
        latest = lambda key: exchange._latest_seq(self.server.connection, "records", key)   # noqa: E731
        exchange.apply_operations(self.server, "c-b", [
            {"op_id": "b-to-c", "table": "records", "key": middle, "op": "upsert", "base": latest(middle),
             "row": {**rows[middle], "status": "superseded", "superseded_by": end,
                     "updated_at": "2026-10-02T12:00:00Z"}},
            {"op_id": "c-moved", "table": "records", "key": end, "op": "upsert", "base": latest(end),
             "row": {**rows[end], "project_id": elsewhere.project_id, "updated_at": "2026-10-02T12:00:00Z"}},
        ], now="2026-10-02T12:00:00Z")
        said = [rows[middle][column] for column in ("text", "kind", "scope", "project_id")]
        [answer] = exchange.apply_operations(self.server, "c-a", [
            {"op_id": "a-to-b", "table": "records", "key": old, "op": "upsert", "base": latest(old),
             "successor_content": said,
             "row": {**rows[old], "status": "superseded", "superseded_by": middle,
                     "updated_at": "2026-10-03T12:00:00Z"}}], now="2026-10-03T12:00:00Z", parents=True,
            transitions=True)
        self.assertEqual("rejected", answer["result"])
        self.assertEqual("active", sync.read_row(self.server.connection, records, old)["status"])

    def test_a_replacement_queued_before_this_version_is_held_to_its_own_place(self) -> None:
        # A retirement queued on 0.12.20 has no snapshot of its replacement,
        # which another computer moved to project Q before the upgraded computer sent it.
        records = sync.table_for("records")
        here = make_repository(self.root / "p-repo", "https://git.example.com/team/p.git")
        there = make_repository(self.root / "q-repo", "https://git.example.com/team/q.git")
        memory = Memory(self.a, agent="codex", clock=Clock(NOW))
        old, new = (memory.remember(text, scope="project", project_path=here).record.id
                    for text in ("The cache is cache-1.", "The cache is cache-2."))
        elsewhere = memory.remember("The queue is queue-1.", scope="project", project_path=there).record
        self.send(self.a, "c-a")
        rows = {key: sync.read_row(self.server.connection, records, key) for key in (old, new)}
        latest = lambda key: exchange._latest_seq(self.server.connection, "records", key)   # noqa: E731
        exchange.apply_operations(self.server, "c-b", [
            {"op_id": "moved", "table": "records", "key": new, "op": "upsert", "base": latest(new),
             "row": {**rows[new], "project_id": elsewhere.project_id, "updated_at": "2026-10-02T12:00:00Z"}}],
            now="2026-10-02T12:00:00Z")
        [answer] = exchange.apply_operations(self.server, "c-a", [
            {"op_id": "queued", "table": "records", "key": old, "op": "upsert", "base": latest(old),
             "row": {**rows[old], "status": "superseded", "superseded_by": new,
                     "updated_at": "2026-10-01T13:00:00Z"}}], now="2026-10-03T12:00:00Z", parents=True,
            transitions=True)
        self.assertEqual("rejected", answer["result"])
        self.assertEqual("active", sync.read_row(self.server.connection, records, old)["status"])

    def test_a_step_waiting_for_its_replacements_move_is_judged_after_it(self) -> None:
        # The replacement is still in Q on the server while the change that moves it to
        # P, which the step names, has not arrived: the step waits, and is taken once the move is in.
        records = sync.table_for("records")
        here = make_repository(self.root / "p-repo", "https://git.example.com/team/p.git")
        there = make_repository(self.root / "q-repo", "https://git.example.com/team/q.git")
        memory = Memory(self.a, agent="codex", clock=Clock(NOW))
        old = memory.remember("The cache is cache-1.", scope="project", project_path=here).record
        new = memory.remember("The cache is cache-2.", scope="project", project_path=there).record.id
        self.send(self.a, "c-a")
        rows = {key: sync.read_row(self.server.connection, records, key) for key in (old.id, new)}
        latest = lambda key: exchange._latest_seq(self.server.connection, "records", key)   # noqa: E731
        retire = {"op_id": "a-retire", "table": "records", "key": old.id, "op": "upsert", "base": latest(old.id),
                  "after": "a-move", "row": {**rows[old.id], "status": "superseded", "superseded_by": new,
                                             "updated_at": "2026-10-02T12:00:00Z"}}
        [waiting] = exchange.apply_operations(self.server, "c-a", [retire], now="2026-10-02T12:00:00Z",
                                              parents=True, transitions=True)
        self.assertEqual(("rejected", "missing_successor", True),
                         (waiting["result"], waiting.get("code"), waiting.get("retry")))
        move = {"op_id": "a-move", "table": "records", "key": new, "op": "upsert", "base": latest(new),
                "row": {**rows[new], "project_id": old.project_id, "updated_at": "2026-10-02T12:00:00Z"}}
        moved, taken = exchange.apply_operations(self.server, "c-a", [move, retire], now="2026-10-02T12:01:00Z",
                                                 parents=True, transitions=True)
        self.assertEqual(("applied", "applied"), (moved["result"], taken["result"]))
        self.assertEqual("superseded", sync.read_row(self.server.connection, records, old.id)["status"])

    def test_a_replacement_into_a_chain_that_ends_out_of_use_is_refused(self) -> None:
        # Another computer forgot the replacement; a computer that had not seen that
        # retires a memory into it.
        records = sync.table_for("records")
        old = self.remember(self.a, "The queue is queue-1.")
        gone = self.remember(self.a, "The queue is queue-1 on port 5672.")
        answers = self.send(self.a, "c-a")
        seq = dict(zip((old, gone), (answer["seq"] for answer in answers)))
        rows = {key: sync.read_row(self.server.connection, records, key) for key in (old, gone)}
        exchange.apply_operations(self.server, "c-b", [
            {"op_id": "forget", "table": "records", "key": gone, "op": "upsert", "base": seq[gone],
             "row": {**rows[gone], "status": "retired", "retired_reason": "forgotten",
                     "updated_at": "2026-10-02T12:00:00Z"}}], now="2026-10-02T12:00:00Z")
        [answer] = exchange.apply_operations(self.server, "c-a", [
            {"op_id": "retire-into", "table": "records", "key": old, "op": "upsert", "base": seq[old],
             "row": {**rows[old], "status": "superseded", "superseded_by": gone,
                     "updated_at": "2026-10-03T12:00:00Z"}}], now="2026-10-03T12:00:00Z", parents=True,
            transitions=True)
        self.assertEqual("rejected", answer["result"])
        self.assertEqual("active", sync.read_row(self.server.connection, records, old)["status"])

    def test_a_loop_longer_than_a_hundred_replacements_is_refused(self) -> None:
        records = sync.table_for("records")
        keys = [self.remember(self.a, f"Service {number} listens on port {9000 + number}.") for number in range(105)]
        answers = self.send(self.a, "c-a")
        seq = dict(zip(keys, (answer["seq"] for answer in answers)))
        operations = []
        for number, key in enumerate(keys):   # keys[0] -> keys[1] -> ... -> keys[104], then keys[104] -> keys[0]
            successor = keys[number + 1] if number + 1 < len(keys) else keys[0]
            row = sync.read_row(self.server.connection, records, key)
            operations.append({"op_id": f"chain-{number}", "table": "records", "key": key, "op": "upsert",
                               "base": seq[key], "row": {**row, "status": "superseded", "superseded_by": successor,
                                                         "updated_at": "2026-10-02T12:00:00Z"}})
        answers = exchange.apply_operations(self.server, "c-a", operations, now="2026-10-02T12:00:00Z")
        self.assertEqual("applied", answers[0]["result"])
        self.assertEqual("rejected", answers[-1]["result"])   # the step that closes the loop

    def test_a_memory_holding_a_secret_is_refused(self) -> None:
        self.remember(self.a, "The build server is build-1.")
        operation = sync.pending_operations(self.a)[0]
        operation["row"]["text"] = f"The deploy token is {FAKE_TOKEN}"
        answer = self.send(self.a, "c-a", [operation])[0]
        self.assertEqual(answer["result"], "rejected")
        self.assertIn("secret", answer["reason"])

    def test_a_memory_holding_an_agent_key_is_refused(self) -> None:
        self.remember(self.a, "The build server is build-1.")
        operation = sync.pending_operations(self.a)[0]
        operation["row"]["text"] = f"The agent key is {accounts.KEY_PREFIX + token_urlsafe(32)}"
        answer = self.send(self.a, "c-a", [operation])[0]
        self.assertEqual(answer["result"], "rejected")
        self.assertIn("secret", answer["reason"])

    def test_a_memory_kept_from_before_the_screening_caught_it_can_still_be_retired(self) -> None:
        record_id = self.remember(self.a, "The build server is build-1.")
        self.send(self.a, "c-a")
        # Saved before the screening knew this shape of secret, so both copies hold it.
        for store in (self.a, self.server):
            store.connection.execute("UPDATE records SET text = ? WHERE id = ?",
                                     (f"The deploy token is {FAKE_TOKEN}", record_id))
        Memory(self.a, agent="codex", clock=Clock("2026-10-01T13:00:00Z")).forget(record_id, reason="holds a secret")
        self.assertEqual([answer["result"] for answer in self.send(self.a, "c-a")], ["applied"])
        row = sync.read_row(self.server.connection, sync.table_for("records"), record_id)
        self.assertEqual((row["status"], row["retired_reason"]), ("retired", "holds a secret"))

    def test_a_known_memory_cannot_be_changed_to_hold_a_secret(self) -> None:
        record_id = self.remember(self.a, "The build server is build-1.")
        self.send(self.a, "c-a")
        Memory(self.a, agent="codex", clock=Clock("2026-10-01T13:00:00Z")).forget(record_id, reason="moved")
        [operation] = sync.pending_operations(self.a)
        operation["row"]["text"] = f"The deploy token is {FAKE_TOKEN}"
        answer = self.send(self.a, "c-a", [operation])[0]
        self.assertEqual(answer["result"], "rejected")
        self.assertEqual(answer["row"]["text"], "The build server is build-1.")

    def test_the_newer_version_wins_when_two_agents_change_one_memory(self) -> None:
        record_id = self.remember(self.a, "The build server is build-1.")
        self.send(self.a, "c-a")
        base = sync.changes_since(self.server, 0)
        sync.apply_pulled(self.b, base["changes"], cursor=base["next"])
        Memory(self.a, agent="codex", clock=Clock("2026-10-01T13:00:00Z")).forget(record_id, reason="gone")
        Memory(self.b, agent="codex", clock=Clock("2026-10-01T12:30:00Z")).forget(record_id, reason="older")
        self.send(self.a, "c-a")
        operation = sync.pending_operations(self.b)[0]
        operation["base"] = base["next"]
        self.assertEqual(self.send(self.b, "c-b", [operation])[0]["result"], "kept_newer")
        row = sync.read_row(self.server.connection, sync.table_for("records"), record_id)
        self.assertEqual(row["retired_reason"], "gone")
        outcome = self.server.connection.execute("SELECT outcome FROM server_conflicts").fetchall()
        self.assertEqual([tuple(item) for item in outcome], [("existing",)])

    def test_a_stamp_from_a_clock_far_ahead_does_not_win_every_later_disagreement(self) -> None:
        record_id = self.remember(self.a, "The build server is build-1.")
        self.send(self.a, "c-a")
        base = sync.changes_since(self.server, 0)
        sync.apply_pulled(self.b, base["changes"], cursor=base["next"])
        Memory(self.a, agent="codex", clock=Clock("9999-12-31T23:59:59Z")).forget(record_id, reason="far ahead")
        self.assertEqual(self.send(self.a, "c-a")[0]["result"], "applied")
        later = "2026-10-01T13:00:00Z"
        Memory(self.b, agent="codex", clock=Clock(later)).forget(record_id, reason="a real later edit")
        operation = sync.pending_operations(self.b)[0]
        operation["base"] = base["next"]
        self.assertEqual(self.send(self.b, "c-b", [operation], now=later)[0]["result"], "applied")
        row = sync.read_row(self.server.connection, sync.table_for("records"), record_id)
        self.assertEqual(row["retired_reason"], "a real later edit")
        outcome = self.server.connection.execute("SELECT outcome FROM server_conflicts").fetchall()
        self.assertEqual([tuple(item) for item in outcome], [("incoming",)])

    def test_a_row_the_server_already_has_is_no_disagreement_and_no_change(self) -> None:
        record_id = self.remember(self.a, "The build server is build-1.")
        self.send(self.a, "c-a")
        latest = sync.latest_change(self.server)
        found = sync.changes_since(self.server, 0)
        sync.apply_pulled(self.b, found["changes"], cursor=found["next"])
        with self.b.transaction():  # as when a computer sends its whole memory again on reconnecting
            self.b.connection.execute("DELETE FROM sync_seen")
            sync.note_all(self.b, "records")
        [operation] = sync.pending_operations(self.b)
        self.assertNotIn("base", operation)
        answer = self.send(self.b, "c-b", [operation])[0]
        self.assertEqual((answer["result"], answer["seq"]), ("applied", latest))
        self.assertEqual(self.server.connection.execute("SELECT COUNT(*) FROM server_conflicts").fetchone()[0], 0)
        self.assertEqual(sync.latest_change(self.server), latest)
        self.assertEqual(sync.read_row(self.server.connection, sync.table_for("records"), record_id)["status"],
                         "active")

    def test_an_applied_change_says_its_change_number_on_the_server(self) -> None:
        self.remember(self.a, "The build server is build-1.")
        self.remember(self.a, "The test server is test-1.")
        answers = self.send(self.a, "c-a")
        self.assertEqual([(answer["result"], answer["seq"]) for answer in answers], [("applied", 1), ("applied", 2)])

    def test_an_agents_own_earlier_change_is_no_disagreement(self) -> None:
        record_id = self.remember(self.a, "The build server is build-1.")
        self.send(self.a, "c-a")
        Memory(self.a, agent="codex", clock=Clock("2026-10-01T11:00:00Z")).forget(record_id, reason="moved")
        self.assertEqual(self.send(self.a, "c-a")[0]["result"], "applied")
        self.assertEqual(self.server.connection.execute("SELECT COUNT(*) FROM server_conflicts").fetchone()[0], 0)

    def test_an_operation_sent_twice_gets_its_first_answer(self) -> None:
        self.remember(self.a, "The build server is build-1.")
        operations = sync.pending_operations(self.a)
        first = exchange.apply_operations(self.server, "c-a", operations, now=NOW)
        again = exchange.apply_operations(self.server, "c-a", operations, now=NOW)
        self.assertEqual(first, again)
        self.assertEqual(sync.latest_change(self.server), 1)

    def test_a_memory_whose_project_has_not_arrived_waits_for_it(self) -> None:
        self.server.connection.execute("PRAGMA foreign_keys = ON")
        self.a.connection.execute(
            "INSERT INTO projects (id, name, remote, created_at, last_seen_at) VALUES ('prj-1', 'web', NULL, ?, ?)",
            (NOW, NOW),
        )
        record_id = self.remember(self.a, "The web app deploys with make deploy.")
        self.a.connection.execute("UPDATE records SET scope = 'project', project_id = 'prj-1' WHERE id = ?",
                                  (record_id,))
        project, record = sync.pending_operations(self.a)
        answer = self.send(self.a, "c-a", [record])[0]
        self.assertEqual(answer["result"], "rejected")
        self.assertIn("project", answer["reason"])
        self.assertEqual([item["result"] for item in self.send(self.a, "c-a", [project, record])],
                         ["applied", "applied"])

    def test_only_maintenance_reviews_can_be_deleted_and_unknown_columns_are_refused(self) -> None:
        record_id = self.remember(self.a, "The build server is build-1.")
        self.send(self.a, "c-a")
        answers = exchange.apply_operations(self.server, "c-a", [
            {"op_id": "x-1", "table": "records", "key": record_id, "op": "delete"},
            {"op_id": "x-2", "table": "records", "key": record_id, "op": "upsert", "row": {"owner": "me"}},
            {"op_id": "x-3", "table": "secrets", "key": "k", "op": "upsert", "row": {}},
            {"op_id": "x-4", "table": "reviews", "key": "f-1", "op": "upsert",
             "row": {"scope_key": "global", "reviewed_at": NOW, "outcome": "reviewed", "failures": 0}},
        ], now=NOW)
        self.assertEqual([answer["result"] for answer in answers], ["rejected", "rejected", "rejected", "applied"])
        deleted = exchange.apply_operations(self.server, "c-a", [
            {"op_id": "x-5", "table": "reviews", "key": "f-1", "op": "delete", "base": answers[3]["seq"]},
        ], now=NOW)
        self.assertEqual("applied", deleted[0]["result"])
        self.assertIsNone(sync.read_row(self.server.connection, sync.table_for("reviews"), "f-1"))
        self.assertIsNotNone(sync.read_row(self.server.connection, sync.table_for("records"), record_id))

    def test_a_review_delete_applies_only_to_the_revision_its_sender_saw(self) -> None:
        reviews = sync.table_for("reviews")

        def upsert(connection_id, op_id, reviewed_at):
            row = {"scope_key": "member:global", "reviewed_at": reviewed_at, "outcome": "reviewed", "failures": 0}
            [answer] = exchange.apply_operations(self.server, connection_id, [
                {"op_id": op_id, "table": "reviews", "key": "member:k-1:v", "op": "upsert", "row": row}], now=NOW)
            return answer["seq"]

        def delete(op_id, base, connection_id="c-a"):
            operation = {"op_id": op_id, "table": "reviews", "key": "member:k-1:v", "op": "delete"}
            if base is not None:
                operation["base"] = base
            return exchange.apply_operations(self.server, connection_id, [operation], now=NOW)[0]

        seen_by_a = upsert("c-a", "u-1", "2025-01-01T00:00:00Z")
        refreshed = upsert("c-b", "u-2", "2026-10-01T12:00:00Z")
        # Compaction drops the older change and its authorship once it is past the 30 days a history witness
        # may still name it.
        self.server.connection.execute("UPDATE changes SET at = '2026-08-01T00:00:00Z', token_at = '2026-08-01T00:00:00Z'")
        exchange.tidy(self.server, now=NOW)
        for op_id, base in (("d-1", seen_by_a), ("d-2", None)):
            with self.subTest(base=base):
                answer = delete(op_id, base)
                self.assertEqual(("kept_newer", refreshed), (answer["result"], answer["seq"]))
                self.assertEqual("2026-10-01T12:00:00Z", answer["row"]["reviewed_at"])
        own = upsert("c-a", "u-3", "2026-10-01T12:00:01Z")  # the sender's own later write counts too
        self.assertEqual("kept_newer", delete("d-3", refreshed)["result"])
        self.assertEqual("applied", delete("d-4", own)["result"])
        self.assertIsNone(sync.read_row(self.server.connection, reviews, "member:k-1:v"))
        self.assertEqual("applied", delete("d-5", None, "c-b")["result"])  # already gone
        conflicts = self.server.connection.execute(
            "SELECT COUNT(*) FROM server_conflicts WHERE tbl = 'reviews' "
            "AND json_extract(incoming, '$.op') = 'delete'").fetchone()[0]
        self.assertEqual(3, conflicts)

    def test_a_computer_behind_gets_the_newer_receipt_back_instead_of_deleting_it(self) -> None:
        self.a.record_review("member:k-1:v", scope_key="member:global", outcome="reviewed",
                             now="2025-01-01T00:00:00Z")
        self.send(self.a, "c-a")
        exchange.apply_operations(self.server, "c-b", [
            {"op_id": "b-1", "table": "reviews", "key": "member:k-1:v", "op": "upsert",
             "row": {"scope_key": "member:global", "reviewed_at": "2026-10-01T12:00:00Z", "outcome": "reviewed",
                     "failures": 0}}], now=NOW)
        with self.a.transaction():
            self.a.delete_review("member:k-1:v")  # an old prune on a computer that has not pulled the refresh
        [answer] = self.send(self.a, "c-a")
        self.assertEqual("kept_newer", answer["result"])
        self.assertEqual("2026-10-01T12:00:00Z", answer["row"]["reviewed_at"])
        self.assertIsNotNone(sync.read_row(self.server.connection, sync.table_for("reviews"), "member:k-1:v"))
        # As every client since 0.12.2 does with a kept_newer answer (connected.push): take the server's row.
        with self.a.transaction():
            sync.apply_pulled(self.a, [{"table": "reviews", "key": "member:k-1:v", "op": "upsert",
                                        "row": answer["row"], "seq": answer["seq"]}])
        self.assertEqual("2026-10-01T12:00:00Z", self.a.review("member:k-1:v")["reviewed_at"])

    def test_a_version_from_before_a_delete_never_brings_the_row_back(self) -> None:
        # A computer that had not seen a delete recreated the row with an old
        # version, such as a failure count after the review that cleared it completed.
        reviews = sync.table_for("reviews")
        key = "maintenance-failed:member:k-1:v"

        def send(connection_id, op_id, op, base, failures=1):
            operation = {"op_id": op_id, "table": "reviews", "key": key, "op": op}
            if op == "upsert":
                operation["row"] = {"scope_key": "maintenance:failed", "reviewed_at": NOW, "outcome": "failed",
                                    "failures": failures}
            if base is not None:
                operation["base"] = base
            return exchange.apply_operations(self.server, connection_id, [operation], now=NOW)[0]

        first = send("c-a", "u-1", "upsert", None)["seq"]
        deleted = send("c-b", "d-1", "delete", first)
        self.assertEqual("applied", deleted["result"])
        for op_id, base in (("u-2", first), ("u-3", None)):
            with self.subTest(base=base):
                stale = send("c-a", op_id, "upsert", base, failures=2)
                self.assertEqual(("kept_newer", True, deleted["seq"]),
                                 (stale["result"], stale.get("deleted"), stale["seq"]))
                self.assertIsNone(sync.read_row(self.server.connection, reviews, key))
        # Made again by a computer that saw the delete: a new version, which the daily tidy keeps with the delete.
        again = send("c-b", "u-4", "upsert", deleted["seq"])
        self.assertEqual("applied", again["result"])
        # Within the 30 days a history witness may name a superseded change, the daily tidy keeps them all.
        exchange.tidy(self.server, now=NOW)
        self.assertEqual(["upsert", "delete", "upsert"], [row[0] for row in self.server.connection.execute(
            "SELECT op FROM changes WHERE tbl = 'reviews' AND key = ? ORDER BY seq", (key,))])
        self.server.connection.execute("UPDATE changes SET at = '2026-08-01T00:00:00Z', token_at = '2026-08-01T00:00:00Z'")
        exchange.tidy(self.server, now=NOW)
        self.assertEqual(["delete", "upsert"], [row[0] for row in self.server.connection.execute(
            "SELECT op FROM changes WHERE tbl = 'reviews' AND key = ? ORDER BY seq", (key,))])
        # A version from before the delete loses to the new one too, and gets it back.
        stale = send("c-a", "u-5", "upsert", first, failures=3)
        self.assertEqual(("kept_newer", again["seq"], 1), (stale["result"], stale["seq"], stale["row"]["failures"]))
        self.assertEqual(1, sync.read_row(self.server.connection, reviews, key)["failures"])
        refused = self.server.connection.execute(
            "SELECT COUNT(*) FROM server_conflicts WHERE tbl = 'reviews' AND json_extract(incoming, '$.op') = 'upsert'"
        ).fetchone()[0]
        self.assertEqual(3, refused)

    def test_a_whole_computer_can_start_an_empty_server(self) -> None:
        for number in range(3):
            self.remember(self.a, f"Service number {number} listens on port 80{number}.")
        with self.a.transaction():
            self.a.connection.execute("DELETE FROM changes")
            for name in SYNCED_TABLES:  # as when a computer that kept its memory alone connects
                sync.note_all(self.a, name)
        operations = sync.pending_operations(self.a)
        answers = exchange.apply_operations(self.server, "c-a", operations, now=NOW)
        self.assertEqual({answer["result"] for answer in answers}, {"applied"})
        self.assertEqual(exchange.summary(self.server)["memories"], 3)

    def test_usage_counts_once_per_use(self) -> None:
        record_id = self.remember(self.a, "The build server is build-1.")
        self.send(self.a, "c-a")
        use = {"op_id": "u-1", "at": NOW, "operation": "recall", "agent": "codex", "query": "build",
               "result_ids": [record_id]}
        self.assertEqual(exchange.add_usage(self.server, "c-a", [use, use], now=NOW), 1)
        self.assertEqual(exchange.add_usage(self.server, "c-a", [use], now=NOW), 0)
        count = self.server.connection.execute("SELECT recall_count FROM records").fetchone()[0]
        self.assertEqual(count, 1)
        self.assertEqual(sync.changes_since(self.server, 1)["changes"], [])

    def test_one_agent_at_a_time_holds_the_maintenance_lease(self) -> None:
        self.assertTrue(exchange.take_lease(self.server, "maintenance", "c-a", seconds=600, now=NOW)["granted"])
        taken = exchange.take_lease(self.server, "maintenance", "c-b", seconds=600, now=NOW)
        self.assertEqual((taken["granted"], taken["until"]), (False, "2026-10-01T12:10:00Z"))
        self.assertTrue(exchange.take_lease(self.server, "maintenance", "c-b", seconds=600,
                                            now="2026-10-01T12:10:01Z")["granted"])
        self.assertFalse(exchange.release_lease(self.server, "maintenance", "c-a"))
        self.assertTrue(exchange.release_lease(self.server, "maintenance", "c-b"))

    def test_a_full_copy_knows_each_rows_number_so_a_deleted_row_can_be_made_again(self) -> None:
        # A computer starting from a copy recreates a row deleted before.
        key = "maintenance-failed:member:k-1:v"
        row = {"scope_key": "maintenance:failed", "reviewed_at": NOW, "outcome": "failed", "failures": 1}
        [made] = exchange.apply_operations(self.server, "c-a", [
            {"op_id": "u-1", "table": "reviews", "key": key, "op": "upsert", "row": row}], now=NOW)
        [deleted] = exchange.apply_operations(self.server, "c-a", [
            {"op_id": "d-1", "table": "reviews", "key": key, "op": "delete", "base": made["seq"]}], now=NOW)
        exchange.make_copy(self.root / "server.db", self.root / "copy.db")
        copy = Store.open(self.root / "copy.db")
        try:
            seen = copy.connection.execute("SELECT seq FROM sync_seen WHERE tbl = 'reviews' AND key = ?",
                                           (key,)).fetchone()[0]
        finally:
            copy.close()
        self.assertEqual(deleted["seq"], seen)
        [again] = exchange.apply_operations(self.server, "c-b", [
            {"op_id": "u-2", "table": "reviews", "key": key, "op": "upsert", "row": row, "base": seen}], now=NOW)
        self.assertEqual("applied", again["result"])

    def test_a_granted_turn_is_renewed_only_while_it_is_the_same_turn(self) -> None:
        # A renewal quietly started a new turn after another computer's.
        mine = exchange.take_lease(self.server, "maintenance", "c-a", seconds=600, now=NOW, want_grant=True)
        grant = mine["grant"]
        # Another process with the same key cannot take it, with or without asking for a grant.
        for want in (True, False):
            self.assertFalse(exchange.take_lease(self.server, "maintenance", "c-a", seconds=600, now=NOW,
                                                 want_grant=want)["granted"])
        self.assertTrue(exchange.take_lease(self.server, "maintenance", "c-a", seconds=600, now=NOW,
                                            grant=grant)["granted"])
        self.assertFalse(exchange.take_lease(self.server, "maintenance", "c-a", seconds=600, now=NOW,
                                             grant="g-other")["granted"])
        # Run out, then held and let go by another computer: the old grant no longer renews anything.
        later_on = "2026-10-01T13:00:00Z"
        theirs = exchange.take_lease(self.server, "maintenance", "c-b", seconds=600, now=later_on, want_grant=True)
        self.assertTrue(theirs["granted"])
        self.assertTrue(exchange.release_lease(self.server, "maintenance", "c-b", grant=theirs["grant"]))
        self.assertFalse(exchange.take_lease(self.server, "maintenance", "c-a", seconds=600, now=later_on,
                                             grant=grant)["granted"])
        # Run out with nobody holding it since: still the same turn.
        again = exchange.take_lease(self.server, "maintenance", "c-a", seconds=600, now=later_on, want_grant=True)
        self.assertTrue(exchange.take_lease(self.server, "maintenance", "c-a", seconds=600,
                                            now="2026-10-01T14:00:00Z", grant=again["grant"])["granted"])
        # Release without the grant does not end a granted turn; with it, it does.
        self.assertFalse(exchange.release_lease(self.server, "maintenance", "c-a"))
        self.assertTrue(exchange.release_lease(self.server, "maintenance", "c-a", grant=again["grant"]))

    def test_a_turn_without_a_grant_works_as_before(self) -> None:
        first = exchange.take_lease(self.server, "maintenance", "c-a", seconds=600, now=NOW)
        self.assertNotIn("grant", first)
        self.assertTrue(exchange.take_lease(self.server, "maintenance", "c-a", seconds=600, now=NOW)["granted"])
        self.assertTrue(exchange.release_lease(self.server, "maintenance", "c-a"))

    def test_a_confirmation_wins_over_an_expiry_made_without_it_in_either_order(self) -> None:
        from knowitall2.learning.maintenance import STATUS_EXPIRY_REASON

        self.assertTrue(STATUS_EXPIRY_REASON.startswith(exchange.STATUS_EXPIRY))
        records = sync.table_for("records")
        for order in ("expiry last", "confirmation last"):
            with self.subTest(order):
                record_id = self.remember(self.a, f"The alpha nightly build is temporarily red ({order}).")
                [sent] = self.send(self.a, "c-a")
                row = sync.read_row(self.server.connection, records, record_id)
                expired = {**row, "status": "retired", "retired_reason": STATUS_EXPIRY_REASON,
                           "updated_at": "2026-10-08T12:00:00Z"}
                confirmed = {**row, "confirmed_at": "2026-10-07T12:00:00Z", "updated_at": "2026-10-07T12:00:00Z"}
                changes = [("c-b", confirmed), ("c-a", expired)]
                if order == "confirmation last":
                    changes.reverse()
                for number, (connection_id, version) in enumerate(changes):
                    exchange.apply_operations(self.server, connection_id, [
                        {"op_id": f"{order}-{number}", "table": "records", "key": record_id, "op": "upsert",
                         "row": version, "base": sent["seq"]}], now="2026-10-08T12:00:00Z")
                kept = sync.read_row(self.server.connection, records, record_id)
                self.assertEqual(("active", "2026-10-07T12:00:00Z"), (kept["status"], kept["confirmed_at"]))

    def test_a_full_copy_holds_the_memory_but_nothing_of_the_servers_own(self) -> None:
        self.remember(self.a, "The build server is build-1.")
        self.send(self.a, "c-a")
        accounts.new_join_code(self.server, "Laptop - Codex", now=NOW)
        latest = exchange.make_copy(self.root / "server.db", self.root / "copy.db")
        self.assertEqual(latest, sync.latest_change(self.server))
        copy = Store.open(self.root / "copy.db")
        try:
            tables = {row[0] for row in copy.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertFalse({name for name in tables if name.startswith("server_")})
            self.assertEqual(copy.connection.execute("SELECT COUNT(*) FROM changes").fetchone()[0], 0)
            self.assertIsNone(copy.get_meta("changes.track"))
            self.assertIn("build-1", Memory(copy).recall("build server", project_path=self.plain))
        finally:
            copy.close()

    def test_a_full_copy_leaves_out_the_uses_and_their_totals_alike(self) -> None:
        record_id = self.remember(self.a, "The build server is build-1.")
        self.send(self.a, "c-a")
        for at in ("2025-01-01T00:00:00Z", NOW):
            self.server.log_usage(at=at, operation="recall", agent="codex", project_id=None, query="build",
                                  record_ids=[record_id])
        self.assertEqual(self.server.roll_up_usage(before="2025-10-01T00:00:00Z"), 1)
        exchange.make_copy(self.root / "server.db", self.root / "copy.db")
        copy = Store.open(self.root / "copy.db")
        try:
            # The uses are the server's bookkeeping, newer ones as rows and older ones as totals: neither comes.
            counts = [copy.connection.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                      for name in ("usage", "usage_totals")]
            self.assertEqual(counts, [0, 0])
            self.assertEqual(copy.record_details(record_id)["uses"], {})
            # Each memory's own "used N times" comes with it.
            self.assertEqual(copy.record_details(record_id)["recall_count"], 2)
        finally:
            copy.close()

    def test_tidying_keeps_only_each_rows_newest_change(self) -> None:
        record_id = self.remember(self.a, "The build server is build-1.")
        self.send(self.a, "c-a")
        Memory(self.a, agent="codex").forget(record_id)
        self.send(self.a, "c-a")
        self.server.connection.execute("UPDATE changes SET at = '2026-08-01T00:00:00Z', token_at = '2026-08-01T00:00:00Z'")
        exchange.tidy(self.server, now=NOW)
        rows = self.server.connection.execute("SELECT tbl, key FROM changes").fetchall()
        self.assertEqual([tuple(row) for row in rows], [("records", record_id)])
        self.assertEqual(sync.changes_since(self.server, 0)["changes"][0]["row"]["status"], "retired")


class BackupTests(TemporaryFolder):
    def test_a_backup_a_day_and_the_last_seven_kept(self) -> None:
        open_store(self.root / "server.db").close()
        folder = self.root / "backups"
        start = datetime(2026, 10, 1, 3, 0, tzinfo=timezone.utc)
        self.assertTrue(backups.due(folder, now=start))
        for day in range(9):
            backups.make(self.root / "server.db", folder, now=start + timedelta(days=day))
        found = backups.backups(folder)
        self.assertEqual(len(found), 7)
        self.assertEqual(backups.made_at(found[0]), start + timedelta(days=8))
        self.assertFalse(backups.due(folder, now=start + timedelta(days=8, hours=23)))
        self.assertTrue(backups.due(folder, now=start + timedelta(days=9)))
        check = sqlite3.connect(str(found[0]))
        try:
            self.assertEqual(check.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            check.close()

    def test_a_burst_of_backups_does_not_push_out_the_daily_ones(self) -> None:
        open_store(self.root / "server.db").close()
        folder = self.root / "backups"
        start = datetime(2026, 10, 1, 3, 0, tzinfo=timezone.utc)
        for day in range(7):
            backups.make(self.root / "server.db", folder, now=start + timedelta(days=day))
        burst = start + timedelta(days=6, hours=2)
        for hour in range(8):  # such as a runaway computer sending changes for hours
            backups.make(self.root / "server.db", folder, now=burst + timedelta(hours=hour))
        kept = [backups.made_at(path) for path in backups.backups(folder)]
        self.assertEqual(kept[:3], [burst + timedelta(hours=hour) for hour in (7, 6, 5)])
        self.assertEqual(kept[3:], [start + timedelta(days=day) for day in range(5, -1, -1)])
        self.assertEqual(backups.made_at(backups.latest(folder)), burst + timedelta(hours=7))


class WebTests(TemporaryFolder):
    def setUp(self) -> None:
        super().setUp()
        self.home = self.root / "server-home"
        self.server = KnowItAll2Server(self.home, port=0, housekeeping_seconds=3600)
        self.thread = threading.Thread(target=self.server.serve, daemon=True)
        self.thread.start()
        self.address = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self) -> None:
        self.server.stop()
        self.thread.join(timeout=5)
        super().tearDown()

    def join_code(self, name: str = "Workstation - Codex") -> str:
        store = self.server.open()
        try:
            return accounts.new_join_code(store, name, now=self.server.clock())["code"]
        finally:
            store.close()

    def client(self, name: str = "Workstation - Codex", agent: str = "codex") -> RemoteClient:
        client = RemoteClient(self.address, agent=agent, computer="desk")
        client.join(self.join_code(name))
        return client

    def test_health_needs_no_key_and_shows_no_memories(self) -> None:
        found = RemoteClient(self.address).health()
        self.assertEqual((found["product"], found["api"]), ("knowitall2", 1))
        with urllib.request.urlopen(self.address + "/", timeout=5) as response:
            self.assertIn(b"<title>KnowItAll2 server</title>", response.read())

    def test_every_other_call_needs_a_key(self) -> None:
        for call in (lambda c: c.hello(), lambda c: c.changes(0), lambda c: c.push([]), lambda c: c.copy()):
            with self.assertRaises(RemoteError) as raised:
                call(RemoteClient(self.address, key="kia_not-a-real-key"))
            self.assertEqual(raised.exception.status, 401)

    def test_two_agents_share_one_memory(self) -> None:
        codex, claude = self.client(), self.client("Workstation - Claude Code", "claude-code")
        hello = claude.hello()
        self.assertEqual((hello["connection"]["agent"], hello["connection"]["computer"]), ("claude-code", "desk"))
        a, b = computer(self.root, "a"), computer(self.root, "b")
        try:
            record_id = self.remember(a, "The build server is build-1.")
            operations = sync.pending_operations(a)
            answer = codex.push(operations)
            self.assertEqual(answer["results"][0]["result"], "applied")
            sync.acknowledge(a, operations)
            found = claude.changes(0)
            sync.apply_pulled(b, found["changes"], cursor=found["next"])
            self.assertIn(record_id, Memory(b).recall("build server", project_path=self.plain))
        finally:
            a.close()
            b.close()

    def test_history_upload_keeps_a_newer_project_and_applies_the_rest(self) -> None:
        author = self.client()
        uploader = self.client("Laptop - Claude Code", "claude-code")
        project = {"id": "p-guide", "name": "Guide", "remote": None, "created_at": NOW, "last_seen_at": NOW}
        change = {"op_id": "project-first", "table": "projects", "key": project["id"], "op": "upsert", "row": project}
        self.assertEqual("applied", author.push([change])["results"][0]["result"])

        uploader.history_enabled = True
        seen = uploader.changes(0)["history"]
        uploader.use_history(seen)
        current = {**project, "name": "Current guide", "last_seen_at": "2026-10-01T14:00:00Z"}
        [saved] = author.push([{**change, "op_id": "project-current", "row": current}])["results"]
        self.assertEqual("applied", saved["result"])

        stale = {**project, "name": "Older guide", "last_seen_at": "2026-10-01T13:00:00Z"}
        older_edit = {**change, "op_id": "project-older", "row": stale, "base": seen["seq"],
                      "lineage": [[seen["seq"], seen["token"]]]}
        local = self.computer("laptop")
        record_id = self.remember(local, "The guide includes an installation checklist.")
        [new_record] = sync.pending_operations(local)
        answer = uploader.push([older_edit, new_record])

        kept, applied = answer["results"]
        self.assertEqual(("kept_newer", current, saved["seq"]), (kept["result"], kept["row"], kept["seq"]))
        self.assertEqual("applied", applied["result"])
        self.assertTrue(answer["history_valid"])
        self.assertEqual((saved["seq"] + 1, applied["seq"]), (answer["latest"], answer["history"]["seq"]))
        store = self.server.open()
        try:
            self.assertEqual(current, sync.read_row(store.connection, sync.table_for("projects"), project["id"]))
            self.assertIsNotNone(store.get(record_id))
            conflicts = store.connection.execute("SELECT tbl, key, outcome FROM server_conflicts").fetchall()
            self.assertEqual([("projects", project["id"], "existing")], [tuple(row) for row in conflicts])
        finally:
            store.close()

    def test_a_new_computer_downloads_a_full_copy(self) -> None:
        client = self.client()
        a = computer(self.root, "a")
        try:
            self.remember(a, "The build server is build-1.")
            client.push(sync.pending_operations(a))
        finally:
            a.close()
        data, latest = client.copy()
        (self.root / "fresh.db").write_bytes(data)
        fresh = Store.open(self.root / "fresh.db")
        try:
            self.assertEqual(latest, 1)
            self.assertIn("build-1", Memory(fresh).recall("build server", project_path=self.plain))
        finally:
            fresh.close()

    def test_guessing_join_codes_is_slowed_down(self) -> None:
        guesser = RemoteClient(self.address)
        for _ in range(JOIN_FAILURES_PER_ADDRESS):
            with self.assertRaises(RemoteError) as raised:
                guesser.join("AAAA-BBBB-CCCC-DDDD")
            self.assertEqual(raised.exception.status, 400)
        with self.assertRaises(RemoteError) as raised:
            guesser.join(self.join_code())
        self.assertEqual(raised.exception.status, 429)

    def test_a_removed_agent_is_turned_away(self) -> None:
        client = self.client()
        store = self.server.open()
        try:
            accounts.remove(store, client.hello()["connection"]["id"], now=self.server.clock())
        finally:
            store.close()
        with self.assertRaises(RemoteError) as raised:
            client.hello()
        self.assertEqual(raised.exception.status, 401)

    def test_the_lease_and_usage_over_the_web(self) -> None:
        codex, claude = self.client(), self.client("Workstation - Claude Code", "claude-code")
        self.assertTrue(codex.lease("maintenance", seconds=600)["granted"])
        self.assertFalse(claude.lease("maintenance", seconds=600)["granted"])
        self.assertTrue(codex.lease("maintenance", release=True)["released"])
        use = {"op_id": "u-1", "at": NOW, "operation": "briefing", "result_ids": []}
        self.assertEqual(claude.usage([use])["added"], 1)

    def test_an_unreachable_server_is_a_plain_error(self) -> None:
        self.server.stop()
        self.thread.join(timeout=5)
        with self.assertRaises(RemoteError) as raised:
            RemoteClient(self.address, timeout=1).health()
        self.assertIn("cannot reach", str(raised.exception))

    def test_a_burst_of_changes_gets_its_own_backup_an_hour_later(self) -> None:
        from datetime import datetime, timedelta, timezone

        from knowitall2.server.web import BACKUP_AFTER_CHANGES

        start = datetime(2026, 10, 2, 16, 0, tzinfo=timezone.utc)
        self.server.housekeeping(now=start)
        store = self.server.open()
        try:
            with store.transaction():
                for number in range(BACKUP_AFTER_CHANGES):
                    store.connection.execute("INSERT INTO changes (tbl, key, op) VALUES ('records', ?, 'upsert')",
                                             (f"k-{number}",))
        finally:
            store.close()
        self.server.housekeeping(now=start + timedelta(minutes=30))
        self.assertEqual(len(backups.backups(self.home / "backups")), 1)
        self.server.housekeeping(now=start + timedelta(hours=1))
        self.assertEqual(len(backups.backups(self.home / "backups")), 2)
        self.server.housekeeping(now=start + timedelta(hours=3))
        self.assertEqual(len(backups.backups(self.home / "backups")), 2)

    def test_head_requests_get_headers_without_a_body(self) -> None:
        request = urllib.request.Request(self.address + "/api/v1/health", method="HEAD")
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual((response.status, response.read()), (200, b""))
            self.assertEqual(response.headers["X-KnowItAll2-API"], "1")

    def test_one_guesser_does_not_lock_out_everyone_else(self) -> None:
        guard = self.server.join_guard
        for number in range(40):
            if guard.begin(f"10.0.0.{number % 8}"):
                guard.end(f"10.0.0.{number % 8}", failed=True)
        self.assertFalse(guard.begin("10.0.0.1"))
        self.assertTrue(guard.begin("10.0.0.99"))

    def test_housekeeping_makes_the_daily_backup(self) -> None:
        self.server.housekeeping()
        self.assertEqual(len(backups.backups(self.home / "backups")), 1)
        self.server.housekeeping()
        self.assertEqual(len(backups.backups(self.home / "backups")), 1)

    def test_housekeeping_folds_uses_older_than_a_year_into_totals(self) -> None:
        store = self.server.open()
        try:
            for at in ("2025-01-01T00:00:00Z", "2026-09-30T00:00:00Z"):
                store.log_usage(at=at, operation="recall", agent="codex", project_id=None, query="router",
                                record_ids=["k-1"])
        finally:
            store.close()
        self.server.housekeeping(now=datetime(2026, 10, 3, tzinfo=timezone.utc))
        store = self.server.open()
        try:
            self.assertEqual(1, store.connection.execute("SELECT COUNT(*) FROM usage").fetchone()[0])
            self.assertEqual([("k-1", "recall", 1)],
                             [tuple(row) for row in store.connection.execute("SELECT * FROM usage_totals")])
        finally:
            store.close()


class ThrottleTests(unittest.TestCase):
    def test_tries_still_running_count_against_the_limit(self) -> None:
        moment = [1000.0]
        guard = Throttle(clock=lambda: moment[0])
        for _ in range(JOIN_FAILURES_PER_ADDRESS):
            self.assertTrue(guard.begin("10.0.0.1"))
        self.assertFalse(guard.begin("10.0.0.1"))  # none has finished, yet a sixth at once is refused
        self.assertTrue(guard.begin("10.0.0.2"))
        guard.end("10.0.0.1", failed=False)
        self.assertTrue(guard.begin("10.0.0.1"))  # a try that worked gives its place back
        for _ in range(JOIN_FAILURES_PER_ADDRESS):
            guard.end("10.0.0.1", failed=True)
        self.assertFalse(guard.begin("10.0.0.1"))
        moment[0] += JOIN_WINDOW_SECONDS + 1
        self.assertTrue(guard.begin("10.0.0.1"))

    def test_an_ipv6_caller_counts_as_its_whole_64_bit_network(self) -> None:
        guard = Throttle()
        for number in range(1, JOIN_FAILURES_PER_ADDRESS + 1):
            self.assertTrue(guard.begin(f"2001:db8::{number}"))
            guard.end(f"2001:db8::{number}", failed=True)
        self.assertFalse(guard.begin("2001:db8::ffff:1"))
        self.assertTrue(guard.begin("2001:db8:0:1::1"))
        self.assertTrue(guard.begin("10.0.0.1"))


class BurstTests(TemporaryFolder):
    def test_many_connections_at_the_same_moment_are_all_answered(self) -> None:
        server = KnowItAll2Server(self.root / "home", port=0)

        def ask(_: int) -> int:
            connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
            try:
                connection.request("GET", "/api/v1/health")
                return connection.getresponse().status
            finally:
                connection.close()

        try:
            with ThreadPoolExecutor(60) as pool:
                answers = [pool.submit(ask, number) for number in range(60)]
                time.sleep(0.3)   # all of them wait before the server accepts the first
                threading.Thread(target=server.serve_forever, daemon=True).start()
                self.assertEqual([200] * 60, [answer.result() for answer in answers])
        finally:
            server.shutdown()
            server.server_close()


class TrustedProxyTests(TemporaryFolder):
    def test_a_proxy_can_be_named_by_address_or_network(self) -> None:
        server = KnowItAll2Server(self.root / "home", port=0, trusted_proxy="172.18.0.0/16, 10.0.0.7, nonsense")
        try:
            self.assertTrue(server.trusts("172.18.4.9"))
            self.assertTrue(server.trusts("10.0.0.7"))
            self.assertFalse(server.trusts("10.0.0.8"))
            self.assertFalse(server.trusts("not an address"))
        finally:
            server.server_close()
        nobody = KnowItAll2Server(self.root / "home", port=0)
        try:
            self.assertFalse(nobody.trusts("127.0.0.1"))
        finally:
            nobody.server_close()


class CommandTests(TemporaryFolder):
    def test_a_join_code_from_the_command_line(self) -> None:
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "home")}):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main(["server-join-code", "Laptop - Codex"]), 0)
        self.assertRegex(output.getvalue(), r"Join code for Laptop - Codex: [A-Z2-9]{4}(-[A-Z2-9]{4}){3}")


if __name__ == "__main__":
    unittest.main()
