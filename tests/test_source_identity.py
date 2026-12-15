"""What a poll keeps about identity and changing state (docs/source-identity-design.md, phase 1): the heartbeat,
state as its latest value, lists confirmed by two polls, unreadable parts kept, identifiers that disappear only
after two polls, generations, and placement from a source's own relations. Synthetic servers only."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _support  # noqa: F401  (puts src on the path)
from test_source_evidence import RECIPE, FakeVCenter
from test_sources import TOKEN, FakeLibreNMS

from knowitall2 import sources, sync
from knowitall2.paths import database_path
from knowitall2.sources import identity, librenms
from knowitall2.store import Store


class PollIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(Path(self.temporary.name) / "home")})
        self.environment.start()
        self.fake = FakeLibreNMS()
        self.store = Store.open(database_path())
        sync.set_tracking(self.store, True)
        self.item = sources.add("librenms", self.fake.url, "Lab LibreNMS")
        sources.set_credential(self.item["id"], TOKEN)
        sources.set_plan(self.store, self.item["id"], librenms.CONNECTOR.suggested_plan())

    def tearDown(self):
        self.store.close()
        self.fake.close()
        self.environment.stop()
        self.temporary.cleanup()

    def poll(self):
        report = sources.poll_one(self.store, sources.link(self.item["id"]))
        self.assertIsNone(report.error)
        return report

    def changes(self, table):
        return self.store.connection.execute("SELECT COUNT(*) FROM changes WHERE tbl = ?", (table,)).fetchone()[0]

    def record(self, name):
        return next(row for row in self.store.observations() if row["name"] == name)

    def binding(self, name):
        observation = self.record(name)["id"]
        return next(row for row in identity.bindings(self.store) if row["observation_id"] == observation
                    and row["inactive_at"] is None)

    def macs(self, name):
        binding = self.binding(name)["id"]
        return {(row["value"], row["carried"]) for row in identity.identifiers(self.store)
                if row["binding_id"] == binding and row["type"] == "mac"}

    def test_the_heartbeat_follows_complete_polls_and_an_unchanged_poll_writes_nothing_else(self):
        beat = identity.heartbeats(self.store)[0]
        self.assertEqual((self.item["id"], 1, {"sets": {"devices": 3}, "unseen": [], "unseen_count": 0}, None),
                         (beat["id"], beat["poll"], json.loads(beat["coverage"]), beat["error"]))
        self.assertEqual(identity.coverage_digest(self.store, self.item["id"]), beat["coverage_digest"])
        self.assertIsNotNone(beat["complete_at"])
        before = {table: self.changes(table) for table in
                  ("observations", "source_bindings", "identifiers", "relations", "source_links")}
        self.poll()
        after = {table: self.changes(table) for table in before}
        self.assertEqual({**before, "source_links": before["source_links"] + 1}, after)
        self.assertEqual(2, identity.heartbeats(self.store)[0]["poll"])
        # A failed poll changes the heartbeat's error only: it never looks like a fresh poll.
        complete = identity.heartbeats(self.store)[0]["complete_at"]
        self.fake.devices_answer = {"status": "ok"}
        self.assertIsNotNone(sources.poll_one(self.store, sources.link(self.item["id"])).error)
        beat = identity.heartbeats(self.store)[0]
        self.assertEqual((2, complete), (beat["poll"], beat["complete_at"]))
        self.assertIn("device list", beat["error"])

    def test_state_keeps_its_latest_value_and_since_when_while_spec_changes_keep_history(self):
        printer = self.record("printer")
        self.assertIn("status", printer["data"]["since"])
        self.fake.devices[2]["status"] = 1
        self.fake.devices[0]["version"] = "6.11.0"
        self.poll()
        printer = self.record("printer")
        self.assertEqual("Up", printer["data"]["fields"]["status"])
        self.assertEqual([], printer["data"]["history"])          # an outage that ended is not history
        self.assertGreaterEqual(printer["data"]["since"]["status"], printer["changed_at"])
        vault = self.record("vault-node")
        self.assertIn("Operating system: linux 6.8.0 → linux 6.11.0", vault["data"]["history"][0]["text"])
        self.assertNotIn("Status", json.dumps(vault["data"]["history"]))

    def test_a_list_changes_only_when_two_complete_polls_in_a_row_agree(self):
        self.assertEqual("198.51.100.7/24", self.record("vault-node")["data"]["fields"]["other_addresses"])
        original = self.fake.server.RequestHandlerClass.do_GET
        addresses = {"value": "203.0.113.9"}

        def flapping(handler):
            if handler.path.startswith("/api/v0/devices/1/ip"):
                return handler.reply(200, {"status": "ok", "addresses": [
                    {"ipv4_address": "192.0.2.42", "ipv4_prefixlen": 24, "port_id": 11},
                    {"ipv4_address": addresses["value"], "ipv4_prefixlen": 24, "port_id": 12}]})
            return original(handler)

        self.fake.server.RequestHandlerClass.do_GET = flapping
        writes = self.changes("observations")
        self.poll()   # seen once: not yet
        self.assertEqual("198.51.100.7/24", self.record("vault-node")["data"]["fields"]["other_addresses"])
        self.assertEqual(writes, self.changes("observations"))
        addresses["value"] = "198.51.100.7"
        self.poll()   # back as it was: the flap wrote nothing
        self.assertEqual(writes, self.changes("observations"))
        addresses["value"] = "203.0.113.9"
        self.poll()
        self.poll()   # twice in a row: now it counts
        self.assertEqual("203.0.113.9/24", self.record("vault-node")["data"]["fields"]["other_addresses"])
        self.assertEqual([], [line for line in self.record("vault-node")["data"]["history"]
                              if "Other addresses" in line["text"]])

    def test_a_pending_list_starts_again_after_the_database_is_put_back(self):
        original = self.fake.server.RequestHandlerClass.do_GET

        def moved(handler):
            if handler.path.startswith("/api/v0/devices/1/ip"):
                return handler.reply(200, {"status": "ok", "addresses": [
                    {"ipv4_address": "192.0.2.42", "ipv4_prefixlen": 24, "port_id": 11},
                    {"ipv4_address": "203.0.113.9", "ipv4_prefixlen": 24, "port_id": 12}]})
            return original(handler)

        self.fake.server.RequestHandlerClass.do_GET = moved
        self.poll()
        # The link's poll count lives beside the database: a database put back from a backup has pending rows
        # older than the count, so the next poll is the first of two again.
        state = sources.status()
        state[self.item["id"]]["attempt"] += 5
        (sources.folder() / sources.STATUS_FILE).write_text(json.dumps(state), encoding="utf-8")
        self.poll()
        self.assertEqual("198.51.100.7/24", self.record("vault-node")["data"]["fields"]["other_addresses"])
        # A whole volume put back keeps the count as it was, but the next poll comes long after: not in a row.
        with self.store.transaction():
            self.store.connection.execute("UPDATE source_pending SET seen_at = '2026-01-01T00:00:00Z'")
        self.poll()
        self.assertEqual("198.51.100.7/24", self.record("vault-node")["data"]["fields"]["other_addresses"])
        self.poll()
        self.assertEqual("203.0.113.9/24", self.record("vault-node")["data"]["fields"]["other_addresses"])

    def test_an_unreadable_part_keeps_what_it_said_and_its_evidence(self):
        vault = self.record("vault-node")
        ports, mac = vault["data"]["tables"]["ports"], vault["data"]["fields"]["mac"]
        macs = self.macs("vault-node")
        self.assertIn(("00:50:56:aa:bb:cc", "192.0.2.42"), macs)
        original = self.fake.server.RequestHandlerClass.do_GET

        def failing(handler):
            if handler.path.startswith("/api/v0/devices/1/ports"):
                return handler.reply(500, {"status": "error"})
            return original(handler)

        self.fake.server.RequestHandlerClass.do_GET = failing
        self.poll()
        self.poll()
        vault = self.record("vault-node")
        self.assertEqual((ports, mac), (vault["data"]["tables"]["ports"], vault["data"]["fields"]["mac"]))
        self.assertEqual(macs, self.macs("vault-node"))
        self.assertEqual(set(), identity.suspended(self.store))
        self.assertIn("ports", json.loads(identity.heartbeats(self.store)[0]["failing"]))

    def test_an_identifier_that_disappears_is_suspended_then_gone_after_a_second_poll(self):
        original = self.fake.server.RequestHandlerClass.do_GET

        def new_nic(handler):
            if handler.path.startswith("/api/v0/devices/1/ports"):
                return handler.reply(200, {"status": "ok", "ports": [
                    {"port_id": 11, "ifName": "ens192", "ifType": "ethernetCsmacd", "ifOperStatus": "up",
                     "ifAdminStatus": "up", "ifPhysAddress": "005056aabbdd"}]})
            return original(handler)

        self.fake.server.RequestHandlerClass.do_GET = new_nic
        self.poll()
        self.assertIn(("00:50:56:aa:bb:dd", ""), self.macs("vault-node"))     # a new one counts at once
        self.assertIn(("00:50:56:aa:bb:cc", ""), self.macs("vault-node"))     # the old one waits...
        suspended = identity.suspended(self.store)
        self.assertTrue(suspended)                                            # ...and is not joined on
        self.poll()
        self.assertNotIn(("00:50:56:aa:bb:cc", ""), self.macs("vault-node"))
        self.assertEqual(set(), identity.suspended(self.store))
        # A MAC change alone is not a new machine.
        self.assertEqual(1, self.binding("vault-node")["generation"])

    def test_a_different_serial_under_the_same_key_is_a_new_generation(self):
        first = self.binding("core-sw")
        self.fake.devices[1]["serial"] = "FOC999"
        self.poll()
        second = self.binding("core-sw")
        self.assertEqual((2, None), (second["generation"], second["inactive_at"]))
        self.assertNotEqual(first["id"], second["id"])
        old = next(row for row in identity.bindings(self.store) if row["id"] == first["id"])
        self.assertIsNotNone(old["inactive_at"])
        serials = {row["value"] for row in identity.identifiers(self.store) if row["binding_id"] == second["id"]
                   and row["type"] == "serial"}
        self.assertEqual({"FOC999"}, serials)


class PlacementTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(Path(self.temporary.name) / "home")})
        self.environment.start()
        self.fake = FakeVCenter()
        self.store = Store.open(database_path())
        sync.set_tracking(self.store, True)
        self.item = sources.add("http", self.fake.url, "Lab vCenter", {"type": "none"})
        sources.set_plan(self.store, self.item["id"], json.loads(RECIPE.read_text(encoding="utf-8")))

    def tearDown(self):
        self.store.close()
        self.fake.close()
        self.environment.stop()
        self.temporary.cleanup()

    def test_vms_run_on_the_host_that_lists_them_and_a_move_ends_the_relation(self):
        by_key = {row["native_key"]: row["id"] for row in identity.bindings(self.store)}
        found = {(row["subject"], row["type"], row["object"]) for row in identity.relations(self.store)}
        self.assertEqual({(by_key["vm-1"], "runs_on", by_key["host-1"]),
                          (by_key["vm-2"], "runs_on", by_key["host-1"])}, found)
        del self.fake.vms["vm-2"]
        self.assertIsNone(sources.poll_one(self.store, sources.link(self.item["id"])).error)
        found = {(row["subject"], row["type"], row["object"]) for row in identity.relations(self.store)}
        self.assertEqual({(by_key["vm-1"], "runs_on", by_key["host-1"])}, found)

    def test_a_powered_off_vms_guest_pairs_are_kept_but_not_seen_now(self):
        vm2 = next(row["id"] for row in identity.bindings(self.store) if row["native_key"] == "vm-2")
        kinds = {(row["type"], row["value"]) for row in identity.identifiers(self.store) if row["binding_id"] == vm2}
        self.assertIn(("mac", "00:50:56:00:00:60"), kinds)
        self.assertIn(("smbios_uuid", "42000000-1111-2222-3333-777788889999"), kinds)


if __name__ == "__main__":
    unittest.main()
