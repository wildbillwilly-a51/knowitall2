"""Typed evidence from linked sources (docs/source-identity-design.md, phase 1): what LibreNMS and a vCenter
recipe say each record is, read from synthetic servers. No real network's names, addresses or serials appear here:
the repository is public."""

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import _support  # noqa: F401  (puts src on the path)
from test_sources import TOKEN, FakeLibreNMS

from knowitall2.sources import librenms, recipe
from knowitall2.sources.http import HttpClient, JsonClient, SourceError

RECIPE = Path(__file__).resolve().parents[1] / "docs" / "recipes" / "vcenter.json"


def _vms():
    return {
        "vm-1": {"vm": "vm-1", "name": "camera-box", "power_state": "POWERED_ON", "cpu_count": 4,
                 "memory_size_MiB": 8192,
                 "guest": {"host_name": "camera-box", "ip_address": "192.0.2.38", "family": "LINUX",
                           "full_name": {"default_message": "Ubuntu Linux (64-bit)"}},
                 "detail": {"identity": {"name": "camera-box", "bios_uuid": "42000000-1111-2222-3333-444455556666",
                                         "instance_uuid": "50000000-aaaa-bbbb-cccc-ddddeeeeffff"},
                            "nics": {"4000": {"mac_address": "00:50:56:00:00:38", "mac_type": "ASSIGNED"}}},
                 "guest_nics": [
                     {"mac_address": "00:50:56:00:00:38", "nic": "4000",
                      "ip": {"ip_addresses": [{"ip_address": "192.0.2.38", "prefix_length": 24},
                                              {"ip_address": "fe80::250:56ff:fe00:38", "prefix_length": 64}]}},
                     {"mac_address": "02:42:ac:11:00:01",
                      "ip": {"ip_addresses": [{"ip_address": "172.17.0.1", "prefix_length": 16}]}}]},
        "vm-2": {"vm": "vm-2", "name": "nvr-vm", "power_state": "POWERED_OFF", "cpu_count": 2, "memory_size_MiB": 4096,
                 "guest": None,
                 "detail": {"identity": {"name": "nvr-vm", "bios_uuid": "42000000-1111-2222-3333-777788889999",
                                         "instance_uuid": "50000000-aaaa-bbbb-cccc-000011112222"},
                            "nics": {"4000": {"mac_address": "00:50:56:00:00:60"}}},
                 "guest_nics": None},
    }


class FakeVCenter:
    """vCenter's Automation API as far as the shipped recipe reads it, with a VM powered off (503 for its guest)."""

    def __init__(self):
        self.vms = _vms()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parts = urlsplit(self.path)
                path, query = parts.path, parse_qs(parts.query)
                if path == "/api/vcenter/vm" and "hosts" in query:
                    listed = [key for key in ("vm-1", "vm-2") if key in outer.vms] if query["hosts"] == ["host-1"] else []
                    return self.reply(200, [outer.summary(key) for key in listed])
                if path == "/api/vcenter/vm":
                    return self.reply(200, [outer.summary(key) for key in outer.vms])
                if path == "/api/vcenter/host":
                    return self.reply(200, [{"host": "host-1", "name": "hv-a.example.net",
                                             "connection_state": "CONNECTED", "power_state": "POWERED_ON"}])
                if path in ("/api/vcenter/datastore", "/api/vcenter/network"):
                    return self.reply(200, [])
                pieces = path.split("/")
                if len(pieces) >= 5 and pieces[:4] == ["", "api", "vcenter", "vm"] and pieces[4] in outer.vms:
                    vm = outer.vms[pieces[4]]
                    rest = "/".join(pieces[5:])
                    if rest == "":
                        return self.reply(200, vm["detail"])
                    if rest == "guest/identity":
                        return self.reply(503, {"error_type": "SERVICE_UNAVAILABLE"}) if vm["guest"] is None \
                            else self.reply(200, vm["guest"])
                    if rest == "guest/networking/interfaces":
                        return self.reply(503, {"error_type": "SERVICE_UNAVAILABLE"}) if vm["guest_nics"] is None \
                            else self.reply(200, vm["guest_nics"])
                return self.reply(404, {"error_type": "NOT_FOUND"})

            def reply(self, status, body):
                data = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def summary(self, key):
        vm = self.vms[key]
        return {name: vm[name] for name in ("vm", "name", "power_state", "cpu_count", "memory_size_MiB")}

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def by_key(records):
    records = records["records"] if isinstance(records, dict) else records
    return {record["key"]: record for record in records}


class VCenterRecipeEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeVCenter()
        self.plan = recipe.CONNECTOR.check_plan(json.loads(RECIPE.read_text(encoding="utf-8")))

    def tearDown(self):
        self.fake.close()

    def collect(self):
        return by_key(recipe.CONNECTOR.collect(HttpClient(self.fake.url, auth={"type": "none"}), self.plan))

    def test_a_running_vm_reports_its_uuids_macs_and_the_addresses_each_interface_carries(self):
        found = self.collect()["vm-1"]
        self.assertEqual([
            {"type": "instance_uuid", "value": "50000000-aaaa-bbbb-cccc-ddddeeeeffff", "part": "detail"},
            {"type": "ip", "value": "192.0.2.38"},
            {"type": "mac", "value": "00:50:56:00:00:38", "part": "detail"},
            {"type": "mac", "value": "00:50:56:00:00:38", "with": "192.0.2.38", "part": "guest_nics"},
            {"type": "name", "value": "camera-box"},
            {"type": "smbios_uuid", "value": "42000000-1111-2222-3333-444455556666", "part": "detail"},
            {"type": "sysname", "value": "camera-box", "part": "guest"},
        ], found["evidence"])
        # The Docker bridge's MAC and the link-local address are never evidence.
        self.assertNotIn("02:42:ac:11:00:01", json.dumps(found["evidence"]))
        self.assertNotIn("unavailable", found)

    def test_a_powered_off_vm_keeps_its_configured_macs_and_says_its_guest_could_not_be_read(self):
        found = self.collect()["vm-2"]
        self.assertIn({"type": "mac", "value": "00:50:56:00:00:60", "part": "detail"}, found["evidence"])
        self.assertFalse([entry for entry in found["evidence"] if entry.get("with")])
        self.assertEqual({"guest_nics": {"fields": [], "tables": []}}, found["unavailable"])
        self.assertEqual("Powered off", found["fields"]["status"])

    def test_placement_comes_from_the_hosts_own_list_of_vms_by_their_ids(self):
        host = self.collect()["host-1"]
        self.assertEqual([{"type": "runs_on", "set": "vms", "key": "vm-1", "direction": "in"},
                          {"type": "runs_on", "set": "vms", "key": "vm-2", "direction": "in"}], host["relations"])
        self.assertIn({"type": "fqdn", "value": "hv-a.example.net"}, host["evidence"])


class RecipeIdentifierCheckTests(unittest.TestCase):
    def base(self, **record):
        return {"recipe": 1, "label": "Lab", "requests": [
            {"name": "items", "path": "/api/items", "format": "json", "items": "$"},
            {"name": "one", "for_each": "items", "single": True, "path": "/api/items/{id}", "format": "json"},
            {"name": "nics", "for_each": "items", "path": "/api/items/{id}/nics", "format": "json"}],
            "records": [{"set": "things", "from": "items", "key": "{id}", "name": "{name}", **record}]}

    def test_a_recipe_can_say_which_value_is_which_but_not_how_strong_it_is(self):
        checked = recipe.check(self.base(identifiers={"serial": "{serial}", "mac": ["{one.nics.*.mac|mac}"],
                                                      "pairs": [{"from": "nics", "mac": "{mac}", "ip": "{ips.*}"}]}))
        self.assertEqual({"serial": ["serial"], "mac": ["one.nics.*.mac|mac"]},
                         checked["records"][0]["identifiers"]["types"])
        for identifiers, words in (
            ({"strong": "{serial}"}, "may name only"),
            ({"name": "{name}"}, "may name only"),
            ({"serial": "SN {serial}"}, "must be one value"),
            ({"serial": "{#nics}"}, "item or of one of its follow-ups"),
            ({"mac": "{nics.mac}"}, "not a single follow-up"),
            ({"pairs": [{"from": "one", "mac": "{mac}", "ip": "{ip}"}]}, "not single"),
            ({"pairs": [{"from": "nics", "mac": "{mac}"}]}, "the MAC of one interface"),
        ):
            with self.subTest(identifiers=identifiers):
                with self.assertRaises(SourceError) as caught:
                    recipe.check(self.base(identifiers=identifiers))
                self.assertIn(words, str(caught.exception))

    def test_classes_relations_and_unknown_statuses_are_checked(self):
        for record, words in (
            ({"fields": {"status": "{state}"}, "classes": {"status": "identity"}}, "classes"),
            ({"classes": {"status": "state"}}, "classes"),
            ({"relations": [{"type": "same_as", "from": "nics", "set": "things", "key": "{id}", "direction": "in"}]},
             "must be one of"),
            ({"relations": [{"type": "runs_on", "from": "nics", "set": "others", "key": "{id}", "direction": "in"}]},
             "no record of this recipe makes"),
        ):
            with self.subTest(record=record):
                with self.assertRaises(SourceError) as caught:
                    recipe.check(self.base(**record))
                self.assertIn(words, str(caught.exception))
        plan = self.base()
        plan["requests"][0]["unknown_on"] = [503]
        with self.assertRaises(SourceError):
            recipe.check(plan)
        plan = self.base()
        plan["requests"][2].update(missing_ok=[404, 503], unknown_on=[503])
        with self.assertRaises(SourceError):
            recipe.check(plan)


class LibreNMSEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeLibreNMS()
        self.plan = librenms.CONNECTOR.check_plan(librenms.CONNECTOR.suggested_plan())

    def tearDown(self):
        self.fake.close()

    def collect(self):
        client = JsonClient(self.fake.url, headers={"X-Auth-Token": TOKEN})
        return by_key(librenms.CONNECTOR.collect(client, self.plan))

    def test_a_device_reports_its_names_serial_and_the_mac_that_carries_its_polled_address(self):
        found = self.collect()["1"]
        kinds = {(entry["type"], entry["value"], entry.get("with", "")) for entry in found["evidence"]}
        self.assertTrue({("fqdn", "vault-node.example.net", ""), ("sysname", "vault-node", ""),
                         ("ip", "192.0.2.42", ""), ("serial", "VM-1", ""),
                         ("mac", "00:50:56:aa:bb:cc", ""), ("mac", "00:50:56:aa:bb:cc", "192.0.2.42")} <= kinds)
        # 198.51.100.7 sits on a port LibreNMS did not list, so no interface is known to carry it.
        self.assertNotIn(("mac", "00:50:56:aa:bb:cc", "198.51.100.7"), kinds)
        self.assertEqual("00:50:56:aa:bb:cc", found["fields"]["mac"])

    def test_the_mac_shown_is_the_polled_interfaces_not_the_first_bridge_that_is_up(self):
        original = self.fake.server.RequestHandlerClass.do_GET

        def with_bridge(handler):
            if handler.path.startswith("/api/v0/devices/1/ports"):
                return handler.reply(200, {"status": "ok", "ports": [
                    {"port_id": 9, "ifName": "br-0a1b", "ifType": "bridge", "ifOperStatus": "up", "ifAdminStatus": "up",
                     "ifPhysAddress": "be:00:00:00:00:01"},
                    {"port_id": 10, "ifName": "docker0", "ifType": "ethernetCsmacd", "ifOperStatus": "up",
                     "ifAdminStatus": "up", "ifPhysAddress": "02:42:00:00:00:01"},
                    {"port_id": 11, "ifName": "ens192", "ifType": "ethernetCsmacd", "ifOperStatus": "up",
                     "ifAdminStatus": "up", "ifPhysAddress": "005056aabbcc"}]})
            return original(handler)

        self.fake.server.RequestHandlerClass.do_GET = with_bridge
        found = self.collect()["1"]
        self.assertEqual("00:50:56:aa:bb:cc", found["fields"]["mac"])
        macs = {entry["value"] for entry in found["evidence"] if entry["type"] == "mac"}
        self.assertEqual({"00:50:56:aa:bb:cc"}, macs)

    def test_librenms_saying_a_device_has_none_is_an_empty_list_not_an_unknown_one(self):
        original = self.fake.server.RequestHandlerClass.do_GET

        def none(handler):
            if handler.path.startswith("/api/v0/devices/2/ip"):
                return handler.reply(404, {"status": "error", "message": "Device 2 does not have any IP addresses"})
            if handler.path.startswith("/api/v0/devices/2/ports"):
                return handler.reply(404, {"status": "error", "message": "No ports found"})
            if handler.path.startswith("/api/v0/devices/1/ports"):
                return handler.reply(404, {"status": "error", "message": "Not found"})
            return original(handler)

        self.fake.server.RequestHandlerClass.do_GET = none
        found = self.collect()
        self.assertNotIn("unavailable", found["2"])
        self.assertNotIn("ports", found["2"]["tables"])
        self.assertEqual(["addresses", "ports"], sorted(found["1"]["unavailable"]))   # any other 404 is unknown

    def test_an_unreadable_port_list_is_unknown_not_empty(self):
        original = self.fake.server.RequestHandlerClass.do_GET

        def failing(handler):
            if handler.path.startswith("/api/v0/devices/2/ports"):
                return handler.reply(500, {"status": "error"})
            if handler.path.startswith("/api/v0/services"):
                return handler.reply(200, {"status": "error", "message": "no list"})
            return original(handler)

        self.fake.server.RequestHandlerClass.do_GET = failing
        found = self.collect()
        self.assertEqual(["addresses", "ports", "services"], sorted(found["2"]["unavailable"]))
        self.assertEqual(librenms.PARTS["ports"], found["2"]["unavailable"]["ports"])
        self.assertEqual(["services"], sorted(found["1"]["unavailable"]))
        self.assertFalse([entry for entry in found["2"]["evidence"] if entry.get("part") == "ports"])


if __name__ == "__main__":
    unittest.main()
