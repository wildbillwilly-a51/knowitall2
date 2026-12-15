"""Linked sources move to the server (docs/source-identity-design.md, "Where links live", phase 1): a computer
connected to a server never polls; a link is staged on the server with the same id, disabled, and enabled only
after the computer that polled it hands it over; and the server keeps what it polls against late or replayed
writes from computers."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _support  # noqa: F401  (puts src on the path)
from test_sources import TOKEN, FakeLibreNMS

from knowitall2 import sources, sync
from knowitall2.paths import database_path
from knowitall2.server import exchange, open_store
from knowitall2.sources import librenms
from knowitall2.sources.http import SourceError
from knowitall2.store import Store

NOW = "2026-12-15T12:00:00Z"


class HomeTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "home")})
        self.environment.start()
        self.fake = FakeLibreNMS()

    def tearDown(self):
        self.fake.close()
        self.environment.stop()
        self.temporary.cleanup()

    def connected(self, value=True):
        return mock.patch("knowitall2.connected.is_connected", return_value=value)


class MovingLinksTests(HomeTestCase):
    def test_a_link_moves_with_its_id_and_is_polled_in_one_place_only(self):
        store = Store.open(database_path())
        sync.set_tracking(store, True)
        try:
            item = sources.add("librenms", self.fake.url, "Lab LibreNMS")
            sources.set_credential(item["id"], TOKEN)
            sources.set_plan(store, item["id"], librenms.CONNECTOR.suggested_plan())
            exported = sources.export_link(item["id"])
            self.assertEqual(item["id"], exported["id"])
            self.assertNotIn(TOKEN, json.dumps(exported))
            self.assertNotIn("credential", exported)
            observed = {row["id"] for row in store.observations()}
            with self.connected():
                # A computer connected to a server polls nothing, links nothing, and is told where to link.
                self.assertEqual([], sources.due(now=10 ** 12))
                self.assertIn("server", sources.poll_one(store, sources.link(item["id"])).error)
                with self.assertRaises(SourceError):
                    sources.add("librenms", "https://monitor.example.net")
                message = sources.handover(store, item["id"])
            self.assertIn("no longer polled here", message)
            self.assertEqual([], sources.links())
            self.assertFalse(sources._secret_path(item["id"]).exists())
            # Nothing it reported is marked gone: the server polls it now.
            self.assertTrue(all(row["gone_at"] is None for row in store.observations()))
            self.assertEqual(observed, {row["id"] for row in store.observations()})
        finally:
            store.close()
        # On the server: staged with the same id, disabled, not polled, until it has a credential and is enabled.
        staged = sources.import_link(exported)
        self.assertEqual((item["id"], False), (staged["id"], staged["enabled"]))
        self.assertEqual([], sources.due(now=10 ** 12))
        with self.assertRaises(SourceError):
            sources.import_link(exported)            # one link per system
        with self.assertRaises(SourceError):
            sources.set_enabled(item["id"], True)    # no credential yet
        sources.set_credential(item["id"], TOKEN)
        sources.set_enabled(item["id"], True)
        self.assertEqual([item["id"]], [entry["id"] for entry in sources.due(now=10 ** 12)])
        server = Store.open(database_path())
        try:
            report = sources.poll_one(server, sources.link(item["id"]))
            self.assertIsNone(report.error)
            self.assertEqual(observed, {row["id"] for row in server.observations()})   # the same records
        finally:
            server.close()

    def test_handover_is_only_for_a_computer_with_a_server(self):
        item = sources.add("librenms", self.fake.url)
        with self.assertRaises(SourceError):
            sources.handover(None, item["id"])


class ServerFenceTests(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.server = open_store(self.root / "server.db")

    def tearDown(self):
        self.server.close()
        super().tearDown()

    def observation(self, origin, name="vault-node"):
        return {"op_id": f"op-{origin}-{name}", "table": "observations", "key": f"obs-{origin}-{name}", "op": "upsert",
                "row": {"id": f"obs-{origin}-{name}", "source": "librenms", "origin": origin, "name": name,
                        "system_id": None, "data": "{}", "changed_at": NOW, "seen_at": None, "gone_at": None}}

    def heartbeat(self, link_id, poll):
        with self.server.transaction():
            self.server.connection.execute(
                "INSERT INTO source_links (id, label, kind, interval_minutes, revision, poll, updated_at) "
                "VALUES (?, 'LibreNMS', 'librenms', 30, 'r1', ?, ?)", (link_id, poll, NOW))

    def test_computers_never_write_what_only_the_server_polls(self):
        for table, row in (("identifiers", {"id": "idf-1", "binding_id": "sb-1", "type": "mac",
                                            "value": "00:50:56:00:00:01", "carried": "", "part": "",
                                            "first_seen_at": NOW, "gone_at": None, "updated_at": NOW}),
                           ("source_links", {"id": "src-00000001", "label": "x", "kind": "librenms", "scope": "",
                                             "interval_minutes": 30, "revision": "r", "reviewed": "", "poll": 1,
                                             "complete_at": NOW, "coverage": "{}", "failing": "[]", "error": None,
                                             "updated_at": NOW})):
            answer = exchange.apply_operations(self.server, "c-a", [
                {"op_id": f"op-{table}", "table": table, "key": row["id"], "op": "upsert", "row": row}], now=NOW)[0]
            self.assertEqual("rejected", answer["result"])
            self.assertIn("only by the server", answer["reason"])

    def test_a_late_write_from_the_computer_that_polled_before_keeps_the_servers_version(self):
        # Before the server polls the link, the computer's records are taken as before.
        self.assertEqual("applied", exchange.apply_operations(
            self.server, "c-a", [self.observation("src-0000000a")], now=NOW)[0]["result"])
        self.heartbeat("src-0000000a", 0)                       # staged, not polled yet: still the computer's
        late = self.observation("src-0000000a")
        late["op_id"] = "op-late-1"
        late["row"]["data"] = '{"fields": {"status": "Up"}}'
        self.assertEqual("applied", exchange.apply_operations(self.server, "c-a", [late], now=NOW)[0]["result"])
        with self.server.transaction():
            self.server.connection.execute("UPDATE source_links SET poll = 1 WHERE id = 'src-0000000a'")
        later = self.observation("src-0000000a")
        later["op_id"] = "op-late-2"
        later["row"]["data"] = '{"fields": {"status": "Down"}}'
        answer = exchange.apply_operations(self.server, "c-a", [later], now=NOW)[0]
        self.assertEqual("kept_newer", answer["result"])
        self.assertEqual('{"fields": {"status": "Up"}}', answer["row"]["data"])
        # Another link's records are unaffected.
        self.assertEqual("applied", exchange.apply_operations(
            self.server, "c-a", [self.observation("src-0000000b")], now=NOW)[0]["result"])

    def test_a_full_copy_for_a_new_computer_leaves_out_the_servers_pending_lists(self):
        with self.server.transaction():
            self.server.connection.execute(
                "INSERT INTO source_pending (observation_id, field, revision, value, poll, seen_at) "
                "VALUES ('obs-1', 'list:other_addresses', 'r', '192.0.2.9', 3, ?)", (NOW,))
        target = self.root / "copy.db"
        exchange.make_copy(self.root / "server.db", target)
        copy = Store.open(target)
        try:
            self.assertEqual(0, copy.connection.execute("SELECT COUNT(*) FROM source_pending").fetchone()[0])
        finally:
            copy.close()


if __name__ == "__main__":
    unittest.main()
