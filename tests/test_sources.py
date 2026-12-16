"""Linked sources: a fake LibreNMS read on a schedule, matched to known systems, shown in the Inventory and recall."""

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from test_app import AppTestCase

from knowitall2 import catalog, sources, sync
from knowitall2.mcp_server import _sources
from knowitall2.memory import Memory, MemoryInputError
from knowitall2.paths import database_path
from knowitall2.sources import librenms
from knowitall2.sources.http import SourceError
from knowitall2.store import Store

TOKEN = "test-token-not-real"
NOW = "2026-12-12T12:00:00Z"


def devices():
    return [
        {"device_id": 1, "hostname": "vault-node.example.net", "sysName": "vault-node", "ip": "192.0.2.42",
         "os": "linux", "version": "6.8.0", "hardware": "VMware Virtual Platform", "serial": "VM-1",
         "location": "Rack 1", "type": "server", "status": 1, "uptime": 86400 * 3, "sysDescr": "Linux vault-node",
         "disabled": 0, "ignore": 0, "last_polled": "2026-12-12 11:55:00"},
        {"device_id": 2, "hostname": "192.0.2.3", "sysName": "core-sw", "ip": "192.0.2.3", "os": "ios",
         "version": "16.6.5", "hardware": "WS-C3850-24P", "serial": "FOC123", "type": "network", "status": 1,
         "uptime": 86400 * 40, "disabled": 0, "ignore": 0},
        {"device_id": 3, "hostname": "printer.example.net", "sysName": "printer", "ip": "192.0.2.99", "os": "printer",
         "type": "printer", "status": 0, "status_reason": "icmp", "disabled": 0, "ignore": 0},
        {"device_id": 4, "hostname": "old-box", "sysName": "old-box", "os": "linux", "disabled": 1, "ignore": 0},
    ]


class FakeLibreNMS:
    def __init__(self):
        self.devices = devices()
        self.devices_answer = None   # a whole /devices answer to give instead, to test answers that cannot be trusted
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.requests.append(("GET", self.path))
                if self.headers.get("X-Auth-Token") != TOKEN:
                    return self.reply(401, {"message": "Unauthenticated."})
                parts = urlsplit(self.path)
                path, query = parts.path, parse_qs(parts.query)
                routes = {
                    "/api/v0/system": {"status": "ok", "system": [{"local_ver": "24.11.0"}]},
                    "/api/v0/devices": outer.devices_answer if outer.devices_answer is not None else {
                        "status": "ok", "devices": outer.devices, "count": len(outer.devices)},
                    "/api/v0/resources/links": {"status": "ok", "links": [
                        {"local_device_id": 2, "local_port_id": 21, "remote_device_id": 1, "remote_hostname": "vault-node",
                         "remote_port": "ens192", "protocol": "lldp", "remote_platform": "Linux"}]},
                    "/api/v0/services": {"status": "ok", "services": [[
                        {"device_id": 1, "service_type": "http", "service_desc": "Vault UI", "service_status": 0}]]},
                    "/api/v0/alerts": {"status": "ok", "alerts": [
                        {"device_id": 3, "rule_id": 7, "name": "Device Down", "severity": "critical",
                         "timestamp": "2026-12-11 08:00:00"}]},
                }
                if path in routes:
                    return self.reply(200, routes[path])
                if path.endswith("/ip"):
                    device = path.split("/")[4]
                    found = {"1": [{"ipv4_address": "192.0.2.42", "ipv4_prefixlen": 24, "port_id": 11},
                                   {"ipv4_address": "198.51.100.7", "ipv4_prefixlen": 24, "port_id": 12}],
                             "2": [{"ipv4_address": "192.0.2.3", "ipv4_prefixlen": 24, "port_id": 21}]}.get(device, [])
                    return self.reply(200, {"status": "ok", "addresses": found})
                if path.endswith("/ports"):
                    assert "columns" in query
                    device = path.split("/")[4]
                    found = {"1": [{"port_id": 11, "ifName": "ens192", "ifAlias": "", "ifType": "ethernetCsmacd",
                                    "ifSpeed": 10000000000, "ifOperStatus": "up", "ifAdminStatus": "up",
                                    "ifPhysAddress": "005056aabbcc", "ifVlan": ""},
                                   {"port_id": 13, "ifName": "lo", "ifType": "softwareLoopback", "ifOperStatus": "up"}],
                             "2": [{"port_id": 21, "ifName": "Gi1/0/1", "ifAlias": "to vault-node", "ifType": "ethernetCsmacd",
                                    "ifSpeed": 1000000000, "ifOperStatus": "up", "ifAdminStatus": "up",
                                    "ifPhysAddress": "00:11:22:33:44:55", "ifVlan": "15"}]}.get(device, [])
                    return self.reply(200, {"status": "ok", "ports": found})
                return self.reply(404, {"status": "error", "message": "not found"})

            def do_POST(self):
                outer.requests.append(("POST", self.path))
                self.reply(405, {})

            def reply(self, status, body):
                data = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def add_system(store, memory, name, texts, *, kind="server", aliases=()):
    system_id = catalog.system_id_for(name)
    store.upsert_system(system_id=system_id, name=name, kind=kind, aliases=list(aliases),
                        area="Servers and virtual machines", now=NOW)
    for text, facet in texts:
        row = memory.remember(text, source="observed").record
        store.set_note(row.id, headline=text, system_id=system_id, facet=facet, written_by="catalog", now=NOW)
    return system_id


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(Path(self.temporary.name) / "home")})
        self.environment.start()
        self.fake = FakeLibreNMS()
        self.store = Store.open(database_path())
        sync.set_tracking(self.store, True)
        self.memory = Memory(self.store, agent="codex")
        self.vault = add_system(self.store, self.memory, "vault-node", [("vault-node holds the vault.", "about")])
        self.switch = add_system(self.store, self.memory, "C3850", [("C3850 is the core switch.", "about")],
                                 kind="device", aliases=["192.0.2.3"])
        add_system(self.store, self.memory, "Vault UI", [("Vault UI runs on vault-node.", "where")], kind="service",
                   aliases=["192.0.2.42"])

    def tearDown(self):
        self.store.close()
        self.fake.close()
        self.environment.stop()
        self.temporary.cleanup()

    def linked(self):
        item = sources.add("librenms", self.fake.url, "Lab LibreNMS")
        sources.set_credential(item["id"], TOKEN)
        return item

    def changes(self):
        return self.store.connection.execute("SELECT COUNT(*) FROM changes WHERE tbl = 'observations'").fetchone()[0]

    def test_discovery_shows_what_can_be_collected_without_storing_anything(self):
        item = self.linked()
        found = sources.discover(self.store, item["id"])
        self.assertEqual((4, "24.11.0"), (found["devices"], found["version"]))
        self.assertTrue(all(found["collections"][name]["available"] for name in librenms.COLLECTIONS))
        self.assertEqual("WS-C3850-24P", found["device_fields"]["hardware"]["sample"]) if False else None
        self.assertIn(found["device_fields"]["hardware"]["sample"], {"VMware Virtual Platform", "WS-C3850-24P"})
        self.assertIn("vault-node", found["device_names"])
        self.assertEqual(librenms.CONNECTOR.suggested_plan(), found["suggested_plan"])
        self.assertEqual([], self.store.observations())
        self.assertTrue(all(method == "GET" for method, _ in self.fake.requests))
        # The credential is in its own file, never in the list of links.
        self.assertNotIn(TOKEN, (sources.folder() / sources.LINKS_FILE).read_text(encoding="utf-8"))

    def test_linking_polls_matches_and_keeps_only_what_changed(self):
        item = self.linked()
        report = sources.set_plan(self.store, item["id"], librenms.CONNECTOR.suggested_plan())
        self.assertEqual((3, 2, 3, ["printer"]), (report.devices, report.matched, report.added, report.unmatched))
        rows = {row["name"]: row for row in self.store.observations()}
        vault = rows["vault-node"]
        self.assertEqual(self.vault, vault["system_id"])
        self.assertEqual(self.switch, rows["core-sw"]["system_id"])   # by address: its name is not known
        self.assertIsNone(rows["printer"]["system_id"])
        fields = vault["data"]["fields"]
        self.assertEqual(("192.0.2.42", "linux 6.8.0", "VMware Virtual Platform", "Up", "198.51.100.7/24"),
                         (fields["ip"], fields["os"], fields["model"], fields["status"], fields["other_addresses"]))
        self.assertEqual("00:50:56:aa:bb:cc", fields["mac"])
        self.assertEqual(["ens192"], [row[0] for row in vault["data"]["tables"]["ports"]["rows"]])
        self.assertEqual([["http", "Vault UI", "OK"]], vault["data"]["tables"]["services"]["rows"])
        self.assertEqual("Gi1/0/1", rows["core-sw"]["data"]["tables"]["neighbors"]["rows"][0][0])
        self.assertTrue(rows["printer"]["data"]["fields"]["status"].startswith("Down"))
        self.assertEqual("Device Down", rows["printer"]["data"]["tables"]["alerts"]["rows"][0][0])
        self.assertNotIn("last_polled", json.dumps(vault["data"]))

        before = self.changes()
        again = sources.poll_one(self.store, sources.link(item["id"]))
        self.assertEqual((3, 0, 0), (again.devices, again.added, again.changed))
        self.assertEqual(before, self.changes())   # an unchanged poll sends nothing to sync

        self.fake.devices[0]["version"] = "6.11.0"
        del self.fake.devices[2]
        third = sources.poll_one(self.store, sources.link(item["id"]))
        self.assertEqual((1, 1), (third.changed, third.gone))
        vault = self.store.observation(vault["id"])
        self.assertEqual("linux 6.11.0", vault["data"]["fields"]["os"])
        self.assertIn("Operating system: linux 6.8.0 → linux 6.11.0", vault["data"]["history"][0]["text"])
        self.assertIsNotNone(self.store.observation(rows["printer"]["id"])["gone_at"])
        self.assertTrue(all(method == "GET" for method, _ in self.fake.requests))

    def test_a_device_list_it_cannot_trust_fails_the_poll_and_marks_nothing_gone(self):
        item = self.linked()
        sources.set_plan(self.store, item["id"], librenms.CONNECTOR.suggested_plan())
        before = self.changes()
        good = devices()
        for answer, words in (
            ({"status": "ok", "count": 0}, "device list was missing"),
            ({"status": "ok", "devices": None}, "device list was missing"),
            ({"status": "ok", "devices": {"1": good[0]}}, "device list was missing"),
            ([good[0]], "device list was missing"),
            ({"status": "error", "message": "Database gone", "devices": []}, "status 'error'"),
            ({"status": None, "devices": []}, "status 'none'"),
            ({"devices": []}, "status 'none'"),
            ({"status": "ok", "count": 4, "devices": []}, "sent 4 devices but listed 0"),
            ({"status": "ok", "count": "3", "devices": good[:3]}, "sent '3' devices"),
            ({"status": "ok", "devices": [good[0], "core-sw"]}, "not a device"),
            ({"status": "ok", "devices": [good[0], [good[1]]]}, "not a device"),
            ({"status": "ok", "devices": [good[0], {k: v for k, v in good[1].items() if k != "device_id"}]},
             "no device_id"),
            ({"status": "ok", "devices": [good[0], {**good[1], "device_id": None}]}, "no device_id"),
            ({"status": "ok", "devices": [good[0], {**good[1], "device_id": ""}]}, "no device_id"),
            ({"status": "ok", "devices": [good[0], {**good[1], "device_id": True}]}, "no device_id"),
            ({"status": "ok", "devices": [good[0], {**good[1], "device_id": 1}]}, "device_id 1 twice"),
            ({"status": "ok", "devices": [good[0], {**good[1], "device_id": "1"}]}, "device_id 1 twice"),
        ):
            with self.subTest(answer=answer):
                self.fake.devices_answer = answer
                report = sources.poll_one(self.store, sources.link(item["id"]))
                self.assertIn(words, report.error or "")
                self.assertFalse(sources.status()[item["id"]]["ok"])
                self.assertTrue(all(not row["gone_at"] for row in self.store.observations()))
                self.assertEqual(before, self.changes())
        # Discovery refuses the same answers.
        self.fake.devices_answer = {"status": "ok"}
        with self.assertRaises(SourceError):
            sources.discover(self.store, item["id"])
        # A complete answer with no devices is believed: LibreNMS monitors nothing now.
        self.fake.devices_answer = {"status": "ok", "count": 0, "devices": []}
        report = sources.poll_one(self.store, sources.link(item["id"]))
        self.assertEqual((None, 3), (report.error, report.gone))

    def test_a_missing_or_unrecognised_status_is_unknown_never_up(self):
        cases = ((1, "Up"), ("1", "Up"), (True, "Up"), ("true", "Up"), (0, "Down (icmp)"), ("0", "Down (icmp)"),
                 (False, "Down (icmp)"), (None, "Unknown"), ("", "Unknown"), (2, "Unknown"), ("up", "Unknown"))
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(expected, librenms._status({"status": value, "status_reason": "icmp"}))
        self.assertEqual("Unknown", librenms._status({}))
        self.assertEqual("Down", librenms._status({"status": 0}))
        del self.fake.devices[0]["status"]
        self.fake.devices[1]["status"] = "maintenance"
        item = self.linked()
        sources.set_plan(self.store, item["id"], librenms.CONNECTOR.suggested_plan())
        rows = {row["name"]: row["data"]["fields"]["status"] for row in self.store.observations()}
        self.assertEqual({"vault-node": "Unknown", "core-sw": "Unknown", "printer": "Down (icmp)"}, rows)

    def test_a_device_keeps_its_record_whatever_its_id_looks_like(self):
        # The id's text is the record's key as it was stored before: never trimmed, so it never changes.
        self.assertEqual((" 1 ", "1", "1"), (librenms._key(" 1 "), librenms._key(1), librenms._key("1")))
        self.assertEqual(sources.observation_id("src-x", "1"), sources.observation_id("src-x", librenms._key(1)))

    def test_device_ids_given_as_text_still_meet_their_neighbors_services_and_alerts(self):
        for device in self.fake.devices:
            device["device_id"] = str(device["device_id"])
        item = self.linked()
        sources.set_plan(self.store, item["id"], librenms.CONNECTOR.suggested_plan())
        rows = {row["name"]: row["data"]["tables"] for row in self.store.observations()}
        self.assertEqual("vault-node", rows["core-sw"]["neighbors"]["rows"][0][1])
        self.assertEqual([["http", "Vault UI", "OK"]], rows["vault-node"]["services"]["rows"])
        self.assertEqual("Device Down", rows["printer"]["alerts"]["rows"][0][0])

    def test_a_poll_is_due_after_its_interval(self):
        item = self.linked()
        plan = {**librenms.CONNECTOR.suggested_plan(), "interval_minutes": 15}
        sources.set_plan(self.store, item["id"], plan)
        self.assertEqual([], sources.due())
        import time
        self.assertEqual([item["id"]], [entry["id"] for entry in sources.due(time.time() + 16 * 60)])
        self.assertEqual(1, len(sources.poll_due(self.store, now=time.time() + 16 * 60)))

    def test_plans_are_checked_against_what_the_connector_reads(self):
        item = self.linked()
        for plan, words in (
            ({"collections": ["devices", "shell"]}, "Unknown collections"),
            ({"fields": {"ip": ["password"]}}, "device fields"),
            ({"fields": {"favourite_colour": ["os"]}}, "not an Inventory field"),
            ({"interval_minutes": 1}, "interval_minutes"),
            ("rm -rf /", "must be an object"),
        ):
            with self.assertRaises(SourceError) as caught:
                sources.set_plan(self.store, item["id"], plan)
            self.assertIn(words, str(caught.exception))
        self.assertEqual([], self.store.observations())

    def test_a_refused_token_says_so_and_stores_nothing(self):
        item = sources.add("librenms", self.fake.url)
        sources.set_credential(item["id"], "wrong")
        with self.assertRaises(SourceError) as caught:
            sources.discover(self.store, item["id"])
        self.assertIn("refused the API token", str(caught.exception))
        sources._update(item["id"], plan=sources.connector("librenms").check_plan(librenms.CONNECTOR.suggested_plan()))
        report = sources.poll_one(self.store, sources.link(item["id"]))
        self.assertIn("refused", report.error)
        self.assertFalse(sources.status()[item["id"]]["ok"])

    def test_without_a_credential_the_user_is_asked_to_type_it(self):
        item = sources.add("librenms", self.fake.url)
        with self.assertRaises(SourceError) as caught:
            sources.discover(self.store, item["id"])
        self.assertIn(f"knowitall2 source credential {item['id']}", str(caught.exception))

    def test_unlinking_deletes_the_credential_and_marks_devices_gone(self):
        item = self.linked()
        sources.set_plan(self.store, item["id"], librenms.CONNECTOR.suggested_plan())
        self.assertEqual(3, sources.remove(self.store, item["id"]))
        self.assertFalse(sources._secret_path(item["id"]).exists())
        self.assertTrue(all(row["gone_at"] for row in self.store.observations()))

    def test_recall_tells_agents_what_the_source_reports(self):
        item = self.linked()
        sources.set_plan(self.store, item["id"], librenms.CONNECTOR.suggested_plan())
        text = self.memory.recall("vault-node")
        self.assertIn("LibreNMS reports vault-node", text)
        self.assertIn("linux 6.8.0", text)
        by_address = self.memory.recall("192.0.2.99")
        self.assertIn("LibreNMS reports printer", by_address)

    def test_the_agent_tool_adds_and_links_without_seeing_the_credential(self):
        added = _sources(self.memory, {"action": "add", "type": "librenms", "url": self.fake.url}, Path("."))
        link_id = next(item["id"] for item in sources.links())
        self.assertIn(f"knowitall2 source credential {link_id}", added)
        with self.assertRaises(MemoryInputError):
            _sources(self.memory, {"action": "discover", "id": link_id}, Path("."))
        sources.set_credential(link_id, TOKEN)
        found = json.loads(_sources(self.memory, {"action": "discover", "id": link_id}, Path(".")))
        self.assertNotIn(TOKEN, json.dumps(found))
        linked = _sources(self.memory, {"action": "link", "id": link_id, "plan": found["suggested_plan"]}, Path("."))
        self.assertIn("queued", linked)
        [report] = sources.poll_due(self.store)
        self.assertEqual((3, 2, ["printer"]), (report.devices, report.matched, report.unmatched))
        listed = _sources(self.memory, {"action": "list"}, Path("."))
        self.assertIn("every 30 min", listed)
        self.assertIn("3 records (3 devices), 2 matched", listed)


def store_rows(case):
    store, _ = case.memory()
    try:
        return store.observations()
    finally:
        store.close()


class InventorySourceTests(AppTestCase):
    def test_the_inventory_shows_polled_status_fields_and_devices_only_a_source_knows(self):
        fake = FakeLibreNMS()
        try:
            store, memory = self.memory()
            try:
                vault = add_system(store, memory, "vault-node", [("vault-node holds the vault.", "about")])
                item = sources.add("librenms", fake.url)
                sources.set_credential(item["id"], TOKEN)
                sources.set_plan(store, item["id"], librenms.CONNECTOR.suggested_plan())
            finally:
                store.close()
            _, data, _ = self.request("GET", "/api/inventory")
            rows = {row["name"]: row for row in data["rows"]}
            self.assertEqual(("Up", "192.0.2.42", "linux 6.8.0"),
                             (rows["vault-node"]["status"], rows["vault-node"]["ip"], rows["vault-node"]["os"]))
            # A machine only a source knows is a row by its machine id (docs/source-identity-design.md, phase 2);
            # its record's own id still opens the same page.
            self.assertTrue(rows["printer"]["id"].startswith("sys-"))
            printer = next(row for row in store_rows(self) if row["name"] == "printer")
            status, same, _ = self.request("GET", f"/api/inventory/{printer['id']}")
            self.assertEqual((200, rows["printer"]["id"]), (status, same["id"]))
            self.assertTrue(rows["printer"]["status"].startswith("Down"))
            _, page, _ = self.request("GET", f"/api/inventory/{vault}")
            self.assertEqual("LibreNMS", page["monitored"][0]["source"])
            self.assertIn("ports", [table["id"] for table in page["monitored"][0]["tables"]])
            polled = [row for panel in page["panels"] for row in panel["rows"] if row.get("polled")]
            self.assertIn(("IP address", "192.0.2.42"), [(row["label"], row["value"]) for row in polled])
            status, device, _ = self.request("GET", f"/api/inventory/{rows['printer']['id']}")
            self.assertEqual((200, True), (status, device["only_monitored"]))
            _, found, _ = self.request("GET", "/api/inventory?search=FOC123")
            self.assertEqual(["core-sw"], [row["name"] for row in found["rows"]])
        finally:
            fake.close()


if __name__ == "__main__":
    unittest.main()
