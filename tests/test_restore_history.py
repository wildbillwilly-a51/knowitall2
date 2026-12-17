"""History identity survives ordinary restarts and detects whole-volume forks."""
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

import test_connected as fixtures
from knowitall2 import connected, sync
from knowitall2.remote import HistoryChanged, HistoryLost, RemoteClient, RemoteError
from knowitall2 import server
from knowitall2.server import exchange
from knowitall2.store import SCHEMA_VERSION, Store


class RestoreHistoryTests(fixtures.TwoComputers):
    def setUp(self):
        super().setUp()
        self.connect("a")
        self.connect("b", upload=False)
        with self.on("a") as store:
            self.remember(store, "Synthetic lighthouse stores seven crates.")
        self.sync("a")
        self.sync("b")

    def snapshot(self, name="volume"):
        self.stop_server()
        backup = self.root / name
        shutil.copytree(self.root / "server", backup)
        self.start_server()
        return backup

    def restore(self, backup):
        self.stop_server()
        home = self.root / "server"
        shutil.rmtree(home)
        shutil.copytree(backup, home)
        self.start_server()

    def add(self, computer, text):
        with self.on(computer) as store:
            return self.remember(store, text)

    def add_record(self, store, text):
        return self.remember(store, text)

    def texts(self, computer):
        with self.on(computer) as store:
            return {row[0] for row in store.connection.execute("SELECT text FROM records")}

    def advance_other(self):
        for index in range(4):
            self.add("a", f"Synthetic amber crate number {index}.")
        self.assertIsNone(self.sync("a").problem)

    def test_whole_volume_rewind_hidden_by_another_clients_push_converges(self):
        backup = self.snapshot()
        old_epoch = self.server.epoch
        self.add("b", "Synthetic violet parcel acknowledged before restore.")
        self.assertIsNone(self.sync("b").problem)
        self.restore(backup)
        self.assertEqual(self.server.epoch, old_epoch)
        self.advance_other()
        report = self.sync("b")
        self.assertTrue(report.resent)
        self.assertIsNone(report.problem)
        self.sync("a")
        self.assertEqual(self.texts("a"), self.texts("b"))
        self.assertIn("Synthetic violet parcel acknowledged before restore.", self.texts("a"))

    def test_acknowledged_push_is_protected_even_when_followup_pull_fails(self):
        backup = self.snapshot()
        self.add("b", "Synthetic upload acknowledged above the fetch cursor.")
        original = connected.pull
        calls = []
        def fail_followup(*args):
            calls.append(1)
            if len(calls) == 2:
                raise RemoteError("simulated network loss after acknowledgement")
            return original(*args)
        with mock.patch.object(connected, "pull", side_effect=fail_followup):
            self.assertIsNotNone(self.sync("b").problem)
        with self.on("b") as store:
            self.assertFalse(sync.has_pending(store))
            self.assertGreater(sync.history(store)["seq"], sync.cursor(store))
        self.restore(backup)
        self.advance_other()
        report = self.sync("b")
        self.assertTrue(report.resent)
        self.assertIsNone(report.problem)
        self.sync("a")
        self.assertEqual(self.texts("a"), self.texts("b"))

    def test_restore_between_hello_and_pull_is_retried(self):
        backup = self.snapshot()
        self.add("b", "Synthetic pending replay after a mid-sync restore.")
        self.sync("b")
        original = connected.pull
        restored = []
        def restore_once(*args):
            if not restored:
                restored.append(True)
                self.restore(backup)
            return original(*args)
        with mock.patch.object(connected, "pull", side_effect=restore_once):
            report = self.sync("b")
        self.assertTrue(report.resent)
        self.assertIsNone(report.problem)

    def test_restore_between_pull_and_push_rejects_writes_then_recovers(self):
        backup = self.snapshot()
        self.add("b", "Synthetic row already acknowledged.")
        self.sync("b")
        self.add("b", "Synthetic row pending at restore.")
        original = connected.push
        restored = []
        def restore_once(*args):
            if not restored:
                restored.append(True)
                self.restore(backup)
            return original(*args)
        with mock.patch.object(connected, "push", side_effect=restore_once):
            report = self.sync("b")
        self.assertTrue(report.resent)
        self.assertIsNone(report.problem)
        self.assertEqual(report.refused, 0)

    def test_witness_survives_a_held_cursor_and_rolls_back_atomically(self):
        with self.on("b") as store:
            current = sync.history(store)
            pair = {"seq": current["seq"], "token": current["token"]}
            sync.apply_pulled(store, [], cursor=10, hold=[0], history=pair)
            self.assertEqual(sync.cursor(store), 0)
            self.assertEqual({**pair, "cursor": 0}, sync.history(store))   # it covers the cursor kept with it
            kept = sync.history(store)
            bad = {"seq": current["seq"], "token": "f" * 32}
            with self.assertRaises(sync.SyncError):
                sync.apply_pulled(store, [], cursor=20, history=bad)
            self.assertEqual(sync.cursor(store), 0)
            self.assertEqual(sync.history(store), kept)

    def test_normal_restart_keeps_witness_and_does_not_resend(self):
        self.stop_server()
        self.start_server()
        self.assertFalse(self.sync("b").resent)

    def test_expired_superseded_witness_causes_safe_resend(self):
        self.add("a", "Synthetic newest row for witness retention.")
        self.sync("a")
        with self.on("b") as store:
            witness = sync.history(store)
        server = self.server.open()
        try:
            server.connection.execute("DELETE FROM changes WHERE seq = ?", (witness["seq"],))
        finally:
            server.close()
        self.assertTrue(self.sync("b").resent)

    def test_capability_loss_keeps_every_base_and_goes_on_in_the_older_protocol(self):
        original = RemoteClient.hello
        def legacy(remote):
            result = original(remote)
            for key in ("history_tokens", "history_valid", "history"):
                result.pop(key, None)
            return result
        # Simulate an old server response on all three routes, not just hello.
        json_call = RemoteClient._json
        def legacy_json(remote, *args):
            result = json_call(remote, *args)
            for key in ("history_tokens", "history_valid", "history"):
                result.pop(key, None)
            return result
        # A row this computer is missing although its cursor is past it (an older volume brought back with the
        # older version): losing history makes it fetch everything again (independent review of F-11).
        with self.on("b") as store:
            missing = store.connection.execute("SELECT id FROM records LIMIT 1").fetchone()[0]
            store.set_meta(sync.APPLYING_KEY, "1")
            store.connection.execute("DELETE FROM records WHERE id = ?", (missing,))
            store.connection.execute("DELETE FROM meta WHERE key = ?", (sync.APPLYING_KEY,))
        with mock.patch.object(RemoteClient, "hello", legacy), mock.patch.object(RemoteClient, "_json", legacy_json):
            first = self.sync("b")
            second = self.sync("b")
        with self.on("b") as store:
            self.assertIsNotNone(store.get(missing))
        # Nothing is sent again: a server that stopped keeping history is synced as before,
        # with every base kept, and its epoch and newest change still show a database put back.
        self.assertFalse(first.resent)
        self.assertFalse(second.resent)
        self.assertIsNone(first.problem)
        self.assertIsNone(second.problem)
        with self.on("b") as store:
            self.assertIsNone(sync.history(store))

    def test_a_change_waiting_when_the_server_goes_back_a_version_keeps_its_base(self):
        # B expires a memory, A fetches the expiry and an agent brings the memory back
        # here; the server is put back to a version without history before A sends it. Sent again without its
        # base, the restore lost to the expiry.
        from knowitall2.learning.maintenance import STATUS_EXPIRY_REASON
        from knowitall2.server import web
        with self.on("b") as store:
            record = self.remember(store, "Synthetic gamma build is temporarily red.")
            self.assertIsNone(connected.sync_now(store).problem)
            with store.transaction():
                store.retire(record, reason=STATUS_EXPIRY_REASON, now=fixtures.NOW)
            self.assertIsNone(connected.sync_now(store).problem)
        self.sync("a")
        with self.on("a") as store:
            fixtures.Memory(store, agent="codex", clock=fixtures.Clock(fixtures.NOW)).restore(record)
        routes = {key: value for key, value in web.ROUTES.items() if key != ("POST", "/api/v1/history/push")}
        with mock.patch.dict(web.ROUTES, routes, clear=True), \
                mock.patch.object(exchange, "history_witness", return_value=None), \
                mock.patch.object(sync, "history_witness", return_value=None):
            report = self.sync("a")
        self.assertFalse(report.resent)
        self.assertIsNone(report.problem)
        self.assertEqual("active", self.on_server(record))
        with self.on("a") as store:
            self.assertEqual("active", store.get(record).status)

    def test_a_volume_from_before_history_tokens_backfills_a_different_history(self):
        backup = self.snapshot()
        old = sqlite3.connect(backup / "knowitall2.db")
        old.execute(f"DROP TRIGGER {server.HISTORY_TRIGGER}")
        old.execute("ALTER TABLE changes DROP COLUMN token")
        old.execute("ALTER TABLE changes DROP COLUMN token_at")
        old.commit()
        old.close()
        self.add("b", "Synthetic acknowledged row after a schema-three snapshot.")
        self.sync("b")
        self.restore(backup)
        self.advance_other()
        report = self.sync("b")
        self.assertTrue(report.resent)
        self.assertIsNone(report.problem)
        self.sync("a")
        self.assertEqual(self.texts("a"), self.texts("b"))

    def test_malformed_upload_responses_never_acknowledge_the_outbox(self):
        for index, witness in enumerate((None, {}, {"seq": 1, "token": "bad"}, "missing-capability")):
            with self.subTest(witness=witness), self.on("b") as store:
                self.remember(store, f"Synthetic malformed response parcel number {index}.")
                before = sync.history(store)
                remote = connected.client_for(connected.load(), None)
                remote.history_enabled = True
                original = remote._json
                def corrupt(method, path, body=None):
                    found = original(method, path, body)
                    if method == "POST" and path == "/api/v1/history/push":
                        if witness == "missing-capability":
                            found.pop("history_tokens", None)
                        else:
                            found["history"] = witness
                    return found
                with mock.patch.object(remote, "_json", side_effect=corrupt), self.assertRaises(RemoteError):
                    connected.push(store, remote, {})
                self.assertTrue(sync.has_pending(store))
                self.assertEqual(sync.history(store), before)
                self.assertIsNone(connected.sync_now(store, remote=remote).problem)

    def test_malformed_page_responses_never_commit_cursor_or_witness(self):
        for witness in (None, {}, {"seq": 1, "token": "bad"}, "missing-capability"):
            with self.subTest(witness=witness), self.on("b") as store:
                before, cursor = sync.history(store), sync.cursor(store)
                remote = connected.client_for(connected.load(), None)
                remote.history_enabled = True
                original = remote._json
                def corrupt(*args):
                    found = original(*args)
                    if witness == "missing-capability":
                        found.pop("history_tokens", None)
                    else:
                        found["history"] = witness
                    return found
                with mock.patch.object(remote, "_json", side_effect=corrupt), self.assertRaises(RemoteError):
                    connected.pull(store, remote)
                self.assertEqual(sync.history(store), before)
                self.assertEqual(sync.cursor(store), cursor)

    def test_malformed_http_history_claims_apply_no_operations(self):
        with self.on("b") as store:
            self.remember(store, "Synthetic row refused with malformed HTTP claims.")
            operations = sync.pending_operations(store)
            remote = connected.client_for(connected.load(), None)
            for witness in ("bad", [], {}, {"seq": -1, "token": "f" * 32}, {"seq": 0, "token": "bad"}):
                server = self.server.open()
                before = [server.connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                          for name in ("changes", "server_applied")]
                server.close()
                reply = remote._json("POST", "/api/v1/history/push", {
                    "operations": operations, "history_tokens": 1, "history": witness})
                self.assertFalse(reply["history_valid"])
                server = self.server.open()
                after = [server.connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                         for name in ("changes", "server_applied")]
                server.close()
                self.assertEqual(before, after)

    def test_a_server_without_history_applies_nothing_from_a_checked_push(self):
        # A server put back to a version before history, between the hello and the push,
        # must not take the changes unchecked.
        from knowitall2.server import web
        self.add("b", "Synthetic row sent while the server lost history.")
        routes = {key: value for key, value in web.ROUTES.items() if key != ("POST", "/api/v1/history/push")}
        with self.on("b") as store:
            remote = connected.client_for(connected.load(), None)
            remote.history_enabled = True
            remote.use_history(sync.history(store))
            server_store = self.server.open()
            before = server_store.connection.execute("SELECT COUNT(*) FROM changes").fetchone()[0]
            server_store.close()
            # A server from before history: no checked push, and a hello without history.
            with mock.patch.dict(web.ROUTES, routes, clear=True), \
                    mock.patch.object(exchange, "history_witness", return_value=None), \
                    self.assertRaises(HistoryLost):
                connected.push(store, remote, {})
            server_store = self.server.open()
            after = server_store.connection.execute("SELECT COUNT(*) FROM changes").fetchone()[0]
            server_store.close()
            self.assertEqual(before, after)
            self.assertTrue(sync.has_pending(store))

    def test_a_proxy_hiding_the_checked_push_is_a_sync_problem_not_a_resend(self):
        # The server still keeps history, but something in front of it answers 404 for the checked push: sending
        # everything again would not help, at every sync.
        from knowitall2.server import web
        self.add("b", "Synthetic row sent through a narrow proxy.")
        routes = {key: value for key, value in web.ROUTES.items() if key != ("POST", "/api/v1/history/push")}
        with self.on("b") as store:
            with mock.patch.dict(web.ROUTES, routes, clear=True):
                report = connected.sync_now(store)
            self.assertFalse(report.resent)
            self.assertIn("/api/v1/history/push", report.problem)
            self.assertTrue(sync.has_pending(store))
            self.assertIsNone(connected.sync_now(store).problem)
            self.assertFalse(sync.has_pending(store))

    def test_a_witness_not_asked_for_is_never_kept(self):
        # An older server's hello, then a page from the server updated since.
        with self.on("b") as store:
            store.connection.execute("DELETE FROM meta WHERE key = ?", (sync.HISTORY_KEY,))
            remote = connected.client_for(connected.load(), None)
            remote.history_enabled = False
            self.add("a", "Synthetic row fetched without history.")
            self.sync("a")
            connected.pull(store, remote)
            self.assertIsNone(sync.history(store))

    def test_progress_an_older_version_made_without_the_witness_is_sent_again(self):
        # An older process here moves the cursor on without keeping a witness.
        with self.on("b") as store:
            self.assertFalse(sync.history_uncovered(store))
            store.set_meta(sync.CURSOR_KEY, str(sync.cursor(store) + 1))
            self.assertTrue(sync.history_uncovered(store))
            self.assertTrue(connected.sync_now(store).resent)
            self.assertFalse(sync.history_uncovered(store))

    def test_a_receipt_waits_again_for_its_change_when_the_history_is_put_back_before_it_goes(self):
        # The server took a maintenance turn's edit, the history was put back before its
        # receipt went, and the receipt went first in the resend, while the edit could be refused.
        with self.on("b") as store:
            record = self.add_record(store, "Synthetic relay is relay-1.")
            connected.sync_now(store)
            sync.capture_turn_writes(store)
            with store.transaction():
                store.set_tags(record, ["checked"], now=fixtures.NOW)
                store.record_review("maintenance:test-receipt", scope_key="maintenance:test", outcome="reviewed",
                                    now=fixtures.NOW)
            sync.stop_capture(store)
            operations = sync.pending_operations(store)
            edit = next(item for item in operations if item["table"] == "records")
            receipt = next(item for item in operations if item["table"] == "reviews")
            with store.transaction():   # the server took the edit; the receipt is about to go
                sync.settle_turn_writes(store, edit, "accepted")
                sync.acknowledge(store, [edit])
                self.assertEqual(([], []), sync.unmet_dependencies(store, [receipt]))
            sync.send_everything_again(store)
            receipt = next(item for item in sync.pending_operations(store)
                           if item["table"] == "reviews" and item["key"] == "maintenance:test-receipt")
            with store.transaction():
                blocked, held = sync.unmet_dependencies(store, [receipt])
            self.assertEqual(([], ["maintenance:test-receipt"]), (blocked, [item["key"] for item in held]))

    def test_recovery_keeps_rows_set_aside_and_refused_rows_with_the_refusals(self):
        with self.on("b") as store:
            refused = self.add_record(store, "Synthetic row the server refused.")
            operation = next(item for item in sync.pending_operations(store) if item["key"] == refused)
            with store.transaction():
                sync.quarantine(store, operation, "refused for the test")
                sync.acknowledge(store, [operation])
            entry = {"change": {"table": "records", "key": "k-0000000001", "op": "upsert", "seq": 3,
                                "token": "a" * 32, "row": {}}, "reason": "its project is not here yet"}
            store.set_meta(sync.SET_ASIDE_KEY, json.dumps([entry]))
            sync.send_everything_again(store)
            # Kept, without the number and token of the history before (applied later, it must not be taken
            # for a version seen in this history).
            kept = sync.set_aside(store)
            self.assertEqual([{"change": {"table": "records", "key": "k-0000000001", "op": "upsert", "row": {}},
                               "reason": "its project is not here yet"}], kept)
            self.assertNotIn(refused, {item["key"] for item in sync.pending_operations(store, limit=100000)})
            self.assertIn(refused, {item["key"] for item in sync.rejections(store)})

    def test_a_retirement_whose_replacement_is_nowhere_is_set_aside_not_retried_for_ever(self):
        # The server answers "send its replacement first", and there is none here to send.
        with self.on("b") as store:
            record = self.add_record(store, "Synthetic row retired into nothing.")
            connected.sync_now(store)
            with store.transaction():
                store.connection.execute("UPDATE records SET status = 'superseded', superseded_by = 'k-0000000000' "
                                         "WHERE id = ?", (record,))
            report = connected.sync_now(store)
            self.assertIsNone(report.problem)
            self.assertIn(record, {item["key"] for item in sync.rejections(store)})
            self.assertFalse(sync.has_pending(store))

    def test_an_acknowledged_restore_of_an_expired_memory_survives_the_history_put_back(self):
        # B expires a status, the volume is backed up, an agent on A brings the
        # memory back and the server takes it (based on the expiry); the backup is put back. Sent again without
        # its base, the restore lost to the expiry and the memory left active recall.
        from knowitall2.learning.maintenance import STATUS_EXPIRY_REASON
        with self.on("b") as store:
            record = self.remember(store, "Synthetic beta build is temporarily red.")
            self.assertIsNone(connected.sync_now(store).problem)
            with store.transaction():
                store.retire(record, reason=STATUS_EXPIRY_REASON, now=fixtures.NOW)
            self.assertIsNone(connected.sync_now(store).problem)
        backup = self.snapshot()
        self.sync("a")
        with self.on("a") as store:
            fixtures.Memory(store, agent="codex", clock=fixtures.Clock(fixtures.NOW)).restore(record)
            self.assertIsNone(connected.sync_now(store).problem)
        self.assertEqual("active", self.on_server(record))
        self.restore(backup)
        for index in range(3):   # the restored server gives the same numbers out again
            self.add("b", f"Synthetic later row number {index}.")
        self.assertIsNone(self.sync("b").problem)
        report = self.sync("a")
        self.assertTrue(report.resent)
        self.assertIsNone(report.problem)
        self.assertEqual("active", self.on_server(record))
        with self.on("a") as store:
            self.assertEqual("active", store.get(record).status)
        # The same backup put back again: the version sent again keeps the versions it
        # was sent with, so the expiry is still its proven base.
        self.restore(backup)
        for index in range(3):
            self.add("b", f"Synthetic row after the second restore number {index}.")
        self.assertIsNone(self.sync("b").problem)
        report = self.sync("a")
        self.assertTrue(report.resent)
        self.assertEqual("active", self.on_server(record))
        with self.on("a") as store:
            self.assertEqual("active", store.get(record).status)

    def test_switching_between_two_backups_never_retires_an_active_memory(self):
        # The server kept its own version over the copy sent again, and the copy's
        # versions were chained onto it; with the other backup put back, the retired version then took the active
        # one as its base and retired the memory.
        with self.on("a") as store:
            record = self.remember(store, "Synthetic switch is switch-1.")
            self.assertIsNone(connected.sync_now(store).problem)
        self.sync("b")
        original = self.snapshot()
        tied = "2026-11-20T09:00:00Z"   # in the past, so neither time is held to when it arrived
        with self.on("b") as store:   # one history: tagged, still active
            with store.transaction():
                store.set_tags(record, ["tagged"], now=tied)
            self.assertIsNone(connected.sync_now(store).problem)
        self.sync("a")
        tagged = self.snapshot("tagged-volume")
        self.restore(original)        # the other: retired, at the same time
        server = self.server.open()
        try:
            row = sync.read_row(server.connection, sync.table_for("records"), record)
            base = server.connection.execute("SELECT MAX(seq) FROM changes WHERE tbl = 'records' AND key = ?",
                                             (record,)).fetchone()[0]
            # The other computer's connection: the one that did not make the memory.
            connection_id = server.connection.execute(
                "SELECT id FROM server_connections WHERE id IS NOT (SELECT by_connection FROM changes "
                "WHERE tbl = 'records' AND key = ? ORDER BY seq DESC LIMIT 1) LIMIT 1", (record,)).fetchone()[0]
            exchange.apply_operations(server, connection_id, [{
                "op_id": "retire-tied", "table": "records", "key": record, "op": "upsert", "base": base,
                "row": {**row, "status": "retired", "retired_reason": "no longer true", "updated_at": tied}}],
                now=tied)
        finally:
            server.close()
        self.assertTrue(self.sync("a").resent)
        with self.on("a") as store:
            self.assertEqual("retired", store.get(record).status)   # the server kept its version on the tie
        self.restore(tagged)
        self.assertTrue(self.sync("a").resent)
        self.assertEqual("active", self.on_server(record))
        with self.on("a") as store:
            self.assertEqual("active", store.get(record).status)

    def test_a_delete_sent_again_after_a_restore_ends_the_receipt_it_deleted(self):
        # The delete sent again aimed at the delete itself, which the restored
        # server did not have, and the deleted receipt came back.
        with self.on("a") as store:
            with store.transaction():
                store.record_review("maintenance:test-deleted", scope_key="maintenance:test", outcome="reviewed",
                                    now=fixtures.NOW)
            self.assertIsNone(connected.sync_now(store).problem)
        backup = self.snapshot()
        with self.on("a") as store:
            with store.transaction():
                store.delete_review("maintenance:test-deleted")
            self.assertIsNone(connected.sync_now(store).problem)
        self.restore(backup)
        for index in range(3):
            self.add("b", f"Synthetic row after the receipt was put back number {index}.")
        self.assertIsNone(self.sync("b").problem)
        with self.on("a") as store:
            self.assertTrue(connected.sync_now(store).resent)
            self.assertIsNone(store.review("maintenance:test-deleted"))
        server = self.server.open()
        try:
            self.assertIsNone(server.connection.execute(
                "SELECT 1 FROM reviews WHERE fingerprint = 'maintenance:test-deleted'").fetchone())
        finally:
            server.close()

    def test_a_version_sent_again_and_answered_adjusted_keeps_its_chain(self):
        # The server took the copy sent again but answered with it as it holds it (it
        # keeps the stronger label); taken for the server's own version, the copy lost the versions it was sent
        # with, and a second restore could no longer prove its base.
        with self.on("a") as store:
            record = self.remember(store, "Synthetic delta label is strong.")
            self.assertIsNone(connected.sync_now(store).problem)   # one version
            with store.transaction():
                store.connection.execute("UPDATE records SET verification = 'observed' WHERE id = ?", (record,))
            self.assertIsNone(connected.sync_now(store).problem)   # a later one, built on it
            with store.transaction():   # a weaker label here, which the server will not take
                store.connection.execute("UPDATE records SET verification = 'unverified' WHERE id = ?", (record,))
            sync.send_everything_again(store)   # as after a restore: the row goes with the versions it is built on
            self.assertIsNone(connected.sync_now(store).problem)
            lineage = json.loads(store.connection.execute(
                "SELECT lineage FROM sync_seen WHERE tbl = 'records' AND key = ?", (record,)).fetchone()[0])
            self.assertGreaterEqual(len(lineage), 2)
            self.assertEqual("observed", store.get(record).verification)

    def test_a_fetched_delete_sent_again_does_not_end_a_version_it_never_ended(self):
        # B saw receipt v1; A wrote v2 and deleted it; B fetched only the delete. With
        # the backup holding v1 put back, B's delete sent again must not end v1.
        with self.on("a") as store:
            with store.transaction():
                store.record_review("maintenance:test-v", scope_key="maintenance:test", outcome="reviewed",
                                    now="2026-11-20T09:00:00Z")
            self.assertIsNone(connected.sync_now(store).problem)
        self.sync("b")
        backup = self.snapshot()
        with self.on("a") as store:
            with store.transaction():
                store.record_review("maintenance:test-v", scope_key="maintenance:test", outcome="failed",
                                    now="2026-11-21T09:00:00Z")
            self.assertIsNone(connected.sync_now(store).problem)
            with store.transaction():
                store.delete_review("maintenance:test-v")
            self.assertIsNone(connected.sync_now(store).problem)
        self.sync("b")
        with self.on("b") as store:
            self.assertIsNone(store.review("maintenance:test-v"))
        self.restore(backup)
        with self.on("b") as store:
            self.assertTrue(connected.sync_now(store).resent)
        server = self.server.open()
        try:
            self.assertIsNotNone(server.connection.execute(
                "SELECT 1 FROM reviews WHERE fingerprint = 'maintenance:test-v'").fetchone())
        finally:
            server.close()

    def test_a_receipt_met_before_a_resend_goes_when_this_computers_later_edit_was_taken(self):
        # Independent review of F-11: the resend reopened the receipt's wait on its edit's exact words; this
        # computer's own later edit, taken by the server, no longer matched them and set the receipt aside.
        with self.on("a") as store:
            record = self.remember(store, "Synthetic relay is relay-9.")
            self.assertIsNone(connected.sync_now(store).problem)
            sync.capture_turn_writes(store)
            with store.transaction():
                store.set_tags(record, ["checked"], now="2026-11-20T09:00:00Z")
                store.record_review("maintenance:test-later", scope_key="maintenance:test", outcome="reviewed",
                                    now="2026-11-20T09:00:00Z")
            sync.stop_capture(store)
            self.assertIsNone(connected.sync_now(store).problem)
            with store.transaction():   # this computer's own later edit, taken by the server
                store.connection.execute("UPDATE records SET verification = 'observed' WHERE id = ?", (record,))
            self.assertIsNone(connected.sync_now(store).problem)
            sync.send_everything_again(store)   # a resend with nothing lost (an expired witness, say)
            self.assertIsNone(connected.sync_now(store).problem)
            self.assertNotIn("maintenance:test-later", {item["key"] for item in sync.rejections(store)})
            self.assertFalse(sync.has_pending(store))

    def test_a_retirement_met_before_a_resend_goes_when_its_replacement_was_edited_since(self):
        with self.on("a") as store:
            old = self.remember(store, "Synthetic port is 8080.")
            new = self.remember(store, "Synthetic port is 8081.")
            with store.transaction():
                store.supersede(old, new, reason="replaced", now=fixtures.NOW)
            self.assertIsNone(connected.sync_now(store).problem)
            with store.transaction():   # the replacement's words edited here since, and taken
                store.connection.execute("UPDATE records SET text = 'Synthetic port is 8081 on the proxy.' "
                                         "WHERE id = ?", (new,))
            self.assertIsNone(connected.sync_now(store).problem)
            sync.send_everything_again(store)
            self.assertIsNone(connected.sync_now(store).problem)
            self.assertNotIn(old, {item["key"] for item in sync.rejections(store)})
        self.assertEqual("superseded", self.on_server(old))

    def test_a_retirement_made_after_the_backup_goes_when_this_computer_edited_its_replacement(self):
        # Independent review of F-11: the backup is from before the retirement; this computer then edited the
        # replacement and the server took it. Sent again, the retirement named the replacement's old words, which
        # the server no longer held, and was refused: the old memory stayed in use on the server.
        with self.on("a") as store:
            old = self.remember(store, "Synthetic gateway is gw-1.")
            new = self.remember(store, "Synthetic gateway is gw-2.")
            self.assertIsNone(connected.sync_now(store).problem)
        backup = self.snapshot()
        with self.on("a") as store:
            with store.transaction():
                store.supersede(old, new, reason="replaced", now=fixtures.NOW)
            self.assertIsNone(connected.sync_now(store).problem)
            with store.transaction():
                store.connection.execute("UPDATE records SET text = 'Synthetic gateway is gw-2 behind the firewall.' "
                                         "WHERE id = ?", (new,))
            self.assertIsNone(connected.sync_now(store).problem)
        self.restore(backup)
        for index in range(3):
            self.add("b", f"Synthetic row after the gateway backup number {index}.")
        self.assertIsNone(self.sync("b").problem)
        with self.on("a") as store:
            self.assertTrue(connected.sync_now(store).resent)
            self.assertNotIn(old, {item["key"] for item in sync.rejections(store)})
        self.assertEqual(("superseded", "active"), (self.on_server(old), self.on_server(new)))

    def test_a_retirement_waiting_on_its_new_replacement_goes_after_a_restore_when_the_replacement_was_edited(self):
        # The independent review's case exactly: the replacement was new when the memory was retired (so the
        # retirement waited for it), the backup is from before both, and this computer edited the replacement
        # since, which the server took.
        with self.on("a") as store:
            old = self.remember(store, "Synthetic resolver is dns-1.")
            self.assertIsNone(connected.sync_now(store).problem)
        backup = self.snapshot()
        with self.on("a") as store:
            new = self.remember(store, "Synthetic resolver is dns-2.")
            with store.transaction():
                store.supersede(old, new, reason="replaced", now=fixtures.NOW)
            self.assertIsNone(connected.sync_now(store).problem)
            with store.transaction():
                store.connection.execute("UPDATE records SET text = 'Synthetic resolver is dns-2 on port 53.' "
                                         "WHERE id = ?", (new,))
            self.assertIsNone(connected.sync_now(store).problem)
        self.restore(backup)
        for index in range(3):
            self.add("b", f"Synthetic row after the resolver backup number {index}.")
        self.assertIsNone(self.sync("b").problem)
        with self.on("a") as store:
            self.assertTrue(connected.sync_now(store).resent)
            self.assertNotIn(old, {item["key"] for item in sync.rejections(store)})
        self.assertEqual(("superseded", "active"), (self.on_server(old), self.on_server(new)))

    def test_a_retirement_made_before_the_sync_that_finds_the_restore_goes_after_its_replacement(self):
        # Independent review of F-11, third call: the replacement was edited and taken, the volume put back, and
        # the memory retired here before the next sync. Its change was older than the resend, so it went first,
        # without waiting, and the server refused it against its restored replacement.
        with self.on("a") as store:
            old = self.remember(store, "Synthetic mirror is mirror-1.")
            new = self.remember(store, "Synthetic mirror is mirror-2.")
            self.assertIsNone(connected.sync_now(store).problem)
        backup = self.snapshot()
        with self.on("a") as store:
            with store.transaction():
                store.connection.execute("UPDATE records SET text = 'Synthetic mirror is mirror-2 in the cellar.' "
                                         "WHERE id = ?", (new,))
            self.assertIsNone(connected.sync_now(store).problem)
        self.restore(backup)
        with self.on("a") as store:
            with store.transaction():   # retired here before the sync that finds the restore
                store.supersede(old, new, reason="replaced", now=fixtures.NOW)
            self.assertTrue(connected.sync_now(store).resent)
            self.assertNotIn(old, {item["key"] for item in sync.rejections(store)})
        self.assertEqual(("superseded", "active"), (self.on_server(old), self.on_server(new)))

    def test_a_turn_write_still_to_go_counts_as_unsettled_after_a_resend(self):
        # Independent review of F-11: a row already waiting before the resend is not noted again, and its turn
        # write kept the outcome it had in the history before.
        with self.on("b") as store:
            record = self.add_record(store, "Synthetic turn row waiting to go.")
            connected.sync_now(store)
            turn = sync.capture_turn_writes(store)
            with store.transaction():
                store.set_tags(record, ["checked"], now=fixtures.NOW)
            sync.stop_capture(store)
            operation = next(item for item in sync.pending_operations(store) if item["key"] == record)
            with store.transaction():   # settled in the history before; its change is still here to go
                sync.settle_turn_writes(store, operation, "accepted")
            self.assertEqual(0, sync.turn_outcome(store, turn)["pending"])
            sync.send_everything_again(store)
            self.assertEqual(1, sync.turn_outcome(store, turn)["pending"])

    def test_one_resend_leaves_the_start_of_a_history_and_queues_no_row_twice(self):
        # Independent review of F-11: the resend deleted the witness, so the next round took the computer for one
        # meeting history for the first time and sent everything again, adding every row once more.
        with self.on("b") as store:
            sync.send_everything_again(store)
            self.assertEqual({"seq": 0, "token": "0", "cursor": 0}, sync.history(store))
            self.assertFalse(sync.server_went_back(store, {"history_tokens": 1, "history_valid": True}))
            queued = store.connection.execute("SELECT COUNT(*) FROM changes").fetchone()[0]
            sync.send_everything_again(store)
            self.assertEqual(queued, store.connection.execute("SELECT COUNT(*) FROM changes").fetchone()[0])

    def test_a_settled_receipt_waits_again_for_its_edit_when_both_are_put_back(self):
        # An edit and its receipt both settled, then a restore took both; a newer
        # edit made elsewhere wins the replay, and the receipt must not go as if its edit had landed. (Times in the
        # past: a future one counts for no later than when it arrived, which would make the order a race.)
        with self.on("a") as store:
            record = self.remember(store, "Synthetic relay is relay-1.")
            self.assertIsNone(connected.sync_now(store).problem)
        self.sync("b")
        backup = self.snapshot()
        with self.on("a") as store:
            sync.capture_turn_writes(store)
            with store.transaction():
                store.set_tags(record, ["checked"], now="2026-11-20T09:00:00Z")
                store.record_review("maintenance:test-receipt", scope_key="maintenance:test", outcome="reviewed",
                                    now="2026-11-20T09:00:00Z")
            sync.stop_capture(store)
            self.assertIsNone(connected.sync_now(store).problem)
            self.assertFalse(sync.has_pending(store))
        self.restore(backup)
        with self.on("b") as store:   # a newer edit of the same memory on the restored server
            with store.transaction():
                store.set_tags(record, ["elsewhere"], now="2026-11-20T10:00:00Z")
            self.assertIsNone(connected.sync_now(store).problem)
        with self.on("a") as store:
            report = connected.sync_now(store)
            self.assertTrue(report.resent)
            self.assertIn("maintenance:test-receipt", {item["key"] for item in sync.rejections(store)})
        server = self.server.open()
        try:
            self.assertIsNone(server.connection.execute(
                "SELECT 1 FROM reviews WHERE fingerprint = 'maintenance:test-receipt'").fetchone())
        finally:
            server.close()

    def test_a_met_replacement_wait_names_no_later_change_for_the_server(self):
        # "after" was chosen before the wait was found met, and named a later,
        # unrelated edit of the replacement, which the server could lose to a newer one and refuse the retirement.
        with self.on("b") as store:
            old = self.remember(store, "Synthetic hub is hub-1.")
            new = self.remember(store, "Synthetic hub is hub-2.")
            with store.transaction():
                store.supersede(old, new, reason="replaced", now=fixtures.NOW)
            operations = sync.pending_operations(store)
            replacement = next(item for item in operations if item["key"] == new)
            with store.transaction():   # the server took the replacement as the retirement needs it
                sync.settle_turn_writes(store, replacement, "accepted")
                sync.acknowledge(store, [replacement])
                store.set_tags(new, ["later"], now=fixtures.NOW)   # a later, unrelated edit, still to go
            retirement = next(item for item in sync.pending_operations(store) if item["key"] == old)
            self.assertIn("after", retirement)
            with store.transaction():
                self.assertEqual(([], []), sync.unmet_dependencies(store, [retirement]))
            sync.drop_met_after(store, [retirement])
            self.assertNotIn("after", retirement)

    def test_a_replacement_wait_ends_when_its_version_is_no_longer_replaced(self):
        # A memory replaced and then brought back kept waiting for the memory
        # that had replaced it; with that one replaced by it in turn, both waited at every sync.
        with self.on("b") as store:
            old = self.remember(store, "Synthetic gate is gate-1.")
            new = self.remember(store, "Synthetic gate is gate-2.")
            with store.transaction():
                store.supersede(old, new, reason="replaced", now=fixtures.NOW)
            self.assertTrue(store.connection.execute(
                "SELECT 1 FROM change_after WHERE key = ? AND dep_key = ?", (old, new)).fetchone())
            with store.transaction():
                store.restore(old, verification="unverified", now=fixtures.NOW)
                store.supersede(new, old, reason="replaced back", now=fixtures.NOW)
            operation = next(item for item in sync.pending_operations(store) if item["key"] == old)
            with store.transaction():
                blocked, held = sync.unmet_dependencies(store, [operation])
            self.assertEqual(([], []), (blocked, held))
            self.assertIsNone(store.connection.execute(
                "SELECT 1 FROM change_after WHERE key = ? AND dep_key = ?", (old, new)).fetchone())
            self.assertIsNone(connected.sync_now(store).problem)
            self.assertFalse(sync.has_pending(store))
        self.assertEqual(("active", "superseded"), (self.on_server(old), self.on_server(new)))

    def test_a_turns_refused_write_keeps_its_outcome_through_a_resend(self):
        # Every outcome reset left a refused write, not sent again, unsettled
        # for ever, and the turn waiting for its lease to run out.
        with self.on("b") as store:
            record = self.remember(store, "Synthetic refused turn write.")
            connected.sync_now(store)
            turn = sync.capture_turn_writes(store)
            with store.transaction():
                store.set_tags(record, ["checked"], now=fixtures.NOW)
            sync.stop_capture(store)
            operation = next(item for item in sync.pending_operations(store) if item["key"] == record)
            with store.transaction():
                sync.quarantine(store, operation, "refused for the test")
                sync.settle_turn_writes(store, operation, "refused")
                sync.acknowledge(store, [operation])
            sync.send_everything_again(store)
            outcome = sync.turn_outcome(store, turn)
            self.assertEqual((0, 1), (outcome.get("pending", 0), outcome.get("refused", 0)))

    def test_dismissing_a_refusal_moves_the_witness_with_the_cursor(self):
        # The cursor went back to the start without the witness, so the next
        # sync took it for progress made without it and sent everything again.
        with self.on("b") as store:
            record = self.add_record(store, "Synthetic row refused then dismissed.")
            operation = next(item for item in sync.pending_operations(store) if item["key"] == record)
            with store.transaction():
                sync.quarantine(store, operation, "refused for the test")
                sync.acknowledge(store, [operation])
            [item] = [entry for entry in sync.rejections(store) if entry["key"] == record]
            sync.resolve_rejection(store, item["id"], retry=False)
            self.assertEqual(0, sync.cursor(store))
            self.assertFalse(sync.history_uncovered(store))
            self.assertFalse(connected.sync_now(store).resent)

    def test_upgrade_detects_acknowledgements_even_with_zero_fetch_cursor(self):
        with self.on("b") as store:
            store.set_meta(sync.CURSOR_KEY, "0")
            store.connection.execute("DELETE FROM meta WHERE key IN (?, ?)", (sync.HISTORY_KEY, sync.EPOCH_KEY))
            self.assertIsNotNone(store.connection.execute("SELECT 1 FROM sync_seen LIMIT 1").fetchone())
            self.assertTrue(connected.sync_now(store).resent)

    def test_the_first_check_after_an_update_does_not_read_as_a_server_put_back(self):
        # After updating from a version that kept no history, the one resend is a check: telling the user the
        # server's memory had gone back sent them looking for a restore that never happened.
        with self.on("b") as store:
            store.connection.execute("DELETE FROM meta WHERE key IN (?, ?)", (sync.HISTORY_KEY, sync.EPOCH_KEY))
            report = connected.sync_now(store)
            self.assertEqual("unproven", report.resent_reason)
            self.assertNotIn("gone back", report.describe())
            self.assertIn("nothing was lost", report.describe())
            again = connected.sync_now(store)
            self.assertFalse(again.resent)
            self.assertNotIn("sent its memories", again.describe())

    def test_progress_an_older_version_made_is_checked_not_called_a_restore(self):
        self.add("a", "Synthetic row an older version here fetched.")
        self.sync("a")
        with self.on("b") as store:
            store.set_meta(sync.CURSOR_KEY, str(sync.cursor(store) + 1))
            self.assertNotIn("gone back", connected.sync_now(store).describe())

    def test_a_real_put_back_is_still_called_one(self):
        backup = self.snapshot()
        self.add("a", "Synthetic row the backup never held.")
        self.sync("a")
        self.restore(backup)
        report = self.sync("a")
        self.assertTrue(report.resent)
        self.assertEqual("went_back", report.resent_reason)
        self.assertIn("gone back", report.describe())


class HistoryStorageTests(unittest.TestCase):
    def test_corrupt_local_history_fails_closed_without_erasing_it(self):
        store = Store.in_memory()
        try:
            store.set_meta(sync.HISTORY_KEY, "broken")
            with self.assertRaises(sync.SyncError):
                sync.history(store)
            self.assertEqual(store.get_meta(sync.HISTORY_KEY), "broken")
        finally:
            store.close()

    def test_a_version_the_server_took_and_answered_adjusted_keeps_the_versions_it_was_sent_with(self):
        # The server took the version sent after a restore and answered with it as it
        # holds it (its own use counts, a stronger label); treated as the server's own version, it lost the
        # versions it was sent with, and a second restore could no longer prove its base.
        store = Store.in_memory()
        try:
            old, new = "a" * 32, "b" * 32
            store.connection.execute("INSERT INTO sync_replay (tbl, key, lineage) VALUES ('records', 'k-1', ?)",
                                     (json.dumps([[7, old]]),))
            sync.note_seen(store.connection, "records", "k-1", 9, new, sent=True)
            self.assertEqual([[9, new], [7, old]], json.loads(store.connection.execute(
                "SELECT lineage FROM sync_seen WHERE key = 'k-1'").fetchone()[0]))
            # The same version fetched back keeps what was noted with it.
            sync.note_seen(store.connection, "records", "k-1", 9, new)
            self.assertEqual([[9, new], [7, old]], json.loads(store.connection.execute(
                "SELECT lineage FROM sync_seen WHERE key = 'k-1'").fetchone()[0]))
            # The server's own version (kept over the one sent) does not take the losing copy's versions.
            store.connection.execute("INSERT INTO sync_replay (tbl, key, lineage) VALUES ('records', 'k-2', ?)",
                                     (json.dumps([[7, old]]),))
            sync.note_seen(store.connection, "records", "k-2", 9, new)
            self.assertEqual([[9, new]], json.loads(store.connection.execute(
                "SELECT lineage FROM sync_seen WHERE key = 'k-2'").fetchone()[0]))
        finally:
            store.close()

    def test_only_the_server_has_history_tokens_and_keeps_them_through_older_code(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "server.db"
            store = Store.open(path)
            sync.set_tracking(store, True)
            store.connection.execute("INSERT INTO changes(tbl,key,op) VALUES('records','old','upsert')")
            # A computer's store: the same schema version as before, and no tokens.
            self.assertEqual(store.get_meta("schema_version"), str(SCHEMA_VERSION))
            self.assertNotIn("token", {row[1] for row in store.connection.execute("PRAGMA table_info(changes)")})
            self.assertIsNone(sync.history_witness(store))
            store.close()
            store = server.open_store(path)
            try:
                old = store.connection.execute("SELECT token, token_at FROM changes WHERE key = 'old'").fetchone()
                self.assertRegex(old[0], "^[0-9a-f]{32}$")
                self.assertIsNotNone(old[1])
                store.connection.execute("INSERT INTO changes(tbl,key,op) VALUES('records','new','upsert')")
                new = store.connection.execute("SELECT token FROM changes WHERE key = 'new'").fetchone()[0]
                self.assertRegex(new, "^[0-9a-f]{32}$")
                self.assertNotEqual(old[0], new)
                # Opening again changes nothing; older code rebuilding its change triggers leaves this one alone.
                server.ensure_history_tokens(store)
                self.assertEqual(old[0], store.connection.execute(
                    "SELECT token FROM changes WHERE key = 'old'").fetchone()[0])
                store.set_meta("changes.triggers", "force-rebuild")
                store._ensure_change_triggers()
                store.connection.execute("INSERT INTO changes(tbl,key,op) VALUES('records','later','upsert')")
                self.assertRegex(store.connection.execute(
                    "SELECT token FROM changes WHERE key = 'later'").fetchone()[0], "^[0-9a-f]{32}$")
            finally:
                store.close()
            # A copy for a computer leaves the server's trigger behind.
            copy = Path(folder) / "copy.db"
            exchange.make_copy(path, copy)
            check = sqlite3.connect(copy)
            try:
                self.assertIsNone(check.execute("SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name = ?",
                                                (server.HISTORY_TRIGGER,)).fetchone())
            finally:
                check.close()

    def test_forgetting_the_start_of_a_history_fetches_nothing_again(self):
        # Independent review of F-11: a resend over an older server leaves the start-of-history witness; dropping
        # it then is no sign that history was kept, so nothing is fetched a second time.
        store = Store.in_memory()
        try:
            store.set_meta(sync.CURSOR_KEY, "5")
            store.set_meta(sync.HISTORY_KEY, json.dumps({"seq": 0, "token": "0", "cursor": 0}))
            sync.forget_history(store)
            self.assertEqual(5, sync.cursor(store))
            store.set_meta(sync.HISTORY_KEY, json.dumps({"seq": 7, "token": "a" * 32, "cursor": 5}))
            sync.forget_history(store)
            self.assertEqual(0, sync.cursor(store))
            self.assertIsNone(sync.history(store))
        finally:
            store.close()

    def test_the_base_is_the_newest_version_in_the_lineage_the_server_still_has(self):
        with tempfile.TemporaryDirectory() as folder:
            store = server.open_store(Path(folder) / "server.db")
            try:
                for key in ("k", "k", "other"):
                    store.connection.execute("INSERT INTO changes(tbl,key,op) VALUES('records',?,'upsert')", (key,))
                tokens = dict(store.connection.execute("SELECT seq, token FROM changes"))
                operation = {"op_id": "x", "table": "records", "key": "k", "op": "upsert", "base": 9}
                lost = "f" * 32

                def base(lineage):
                    return exchange._base_from_lineage(store.connection, {**operation, "lineage": lineage}).get("base")

                self.assertEqual(2, base([[2, tokens[2]], [1, tokens[1]]]))      # the newest still here
                self.assertEqual(1, base([[2, lost], [1, tokens[1]]]))           # 2 given out again: not it
                self.assertEqual(1, base([[3, tokens[3]], [1, tokens[1]]]))      # 3 is another row's
                self.assertEqual(1, base([[7, lost], [1, tokens[1]]]))           # 7 is past this row: lost
                self.assertIsNone(base([[7, lost]]))                             # nothing it still has
                # A delete counts only on the version it ended, not on an older one the server holds again.
                self.assertIsNone(exchange._base_from_lineage(store.connection, {
                    **operation, "op": "delete", "lineage": [[7, lost], [1, tokens[1]]]}).get("base"))
                store.connection.execute("DELETE FROM changes WHERE seq = 1")    # tidied in this history
                # Sent with that base (this history), it stays the base; sent again after a restore (no base), a
                # missing number proves nothing: it may have been given out again and tidied away.
                self.assertEqual(1, exchange._base_from_lineage(store.connection, {
                    **operation, "base": 1, "lineage": [[1, tokens[1]]]})["base"])
                without = {key: value for key, value in operation.items() if key != "base"}
                self.assertIsNone(exchange._base_from_lineage(store.connection, {
                    **without, "lineage": [[1, tokens[1]]]}).get("base"))
                self.assertEqual(9, exchange._base_from_lineage(store.connection, operation)["base"])  # none sent
                self.assertEqual(9, exchange._base_from_lineage(            # a malformed one is ignored
                    store.connection, {**operation, "lineage": [[2, "short"]]})["base"])
            finally:
                store.close()

    def test_a_superseded_change_is_kept_thirty_days_from_when_it_was_numbered(self):
        # An evidence-only merge keeps the earlier version's time in ``at``; a witness naming
        # the new change must not be tidied away a day later because of it.
        with tempfile.TemporaryDirectory() as folder:
            store = server.open_store(Path(folder) / "server.db")
            try:
                for _ in range(2):
                    store.connection.execute("INSERT INTO changes(tbl,key,op,at) VALUES('records','k','upsert',"
                                             "'2026-01-01T00:00:00Z')")
                exchange.tidy(store, now=server.iso(server.datetime.now(server.timezone.utc)))
                self.assertEqual(2, store.connection.execute("SELECT COUNT(*) FROM changes").fetchone()[0])
            finally:
                store.close()
