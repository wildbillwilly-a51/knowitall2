"""The identity resolver in shadow mode (docs/source-identity-design.md, phase 1): what it would join, suggest and
keep apart, on synthetic data shaped like the cases that matter. A camera VM seen by both sources joins on its
MAC and address; the camera software that names it stays distinct; a NAS and a VM that share a vendor's name stay
apart; two hypervisors whose reported names cross are never joined by name; a management card sharing its host's
service tag joins nothing; and the answer is the same whichever source polls first."""

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

import _support  # noqa: F401  (puts src on the path)
from test_source_evidence import RECIPE, FakeVCenter
from test_sources import TOKEN, add_system

from knowitall2 import sources, sync
from knowitall2.memory import Memory
from knowitall2.paths import database_path
from knowitall2.sources import identity, librenms, resolve
from knowitall2.store import Store


def _port(port_id, name, mac, kind="ethernetCsmacd"):
    return {"port_id": port_id, "ifName": name, "ifType": kind, "ifOperStatus": "up", "ifAdminStatus": "up",
            "ifPhysAddress": mac}


# device id -> (device fields, ports, addresses as (address, port id))
NETWORK = {
    "1": ({"hostname": "camera-box.example.net", "sysName": "camera-box", "ip": "192.0.2.38", "os": "linux",
           "hardware": "Generic x86 64-bit", "type": "server"},
          [_port(11, "br-77aa", "be:00:00:00:00:01", "bridge"), _port(12, "ens192", "00:50:56:00:00:38")],
          [("192.0.2.38", 12), ("172.18.0.1", 11)]),
    "2": ({"hostname": "nas-1.example.net", "sysName": "nas-1", "ip": "192.0.2.10", "os": "dsm",
           "hardware": "RS1221RP+", "serial": "NASSERIAL01", "type": "storage"},
          [_port(21, "eth0", "00:11:32:00:00:01")], [("192.0.2.10", 21)]),
    "3": ({"hostname": "nvr-vm.example.net", "sysName": "nvr-vm", "ip": "192.0.2.60", "os": "linux",
           "hardware": "Generic x86 64-bit", "type": "server"},
          [_port(31, "eth0", "00:50:56:00:00:60")], [("192.0.2.60", 31)]),
    "4": ({"hostname": "hv-a.example.net", "sysName": "hv-b.example.com", "ip": "192.0.2.20", "os": "vmware-esxi",
           "hardware": "Dell Inc. PowerEdge R430", "serial": "SVCTAGA", "type": "server"},
          [_port(41, "vmk0", "14:18:77:00:00:20")], [("192.0.2.20", 41)]),
    "5": ({"hostname": "hv-a-mgmt.example.net", "sysName": "idrac-a", "ip": "192.0.2.21", "os": "drac",
           "hardware": "PowerEdge R430", "serial": "SVCTAGA", "type": "appliance"},
          [_port(51, "eth0", "14:18:77:00:00:21")], [("192.0.2.21", 51)]),
    "6": ({"hostname": "hv-b.example.net", "sysName": "hv-b.example.net", "ip": "192.0.2.18", "os": "vmware-esxi",
           "hardware": "Dell Inc. DD3300", "serial": "SVCTAGB", "type": "server"},
          [_port(61, "vmk0", "78:ac:44:00:00:18")], [("192.0.2.18", 61)]),
}


class FakeMonitor:
    """LibreNMS for the network above."""

    def __init__(self):
        devices = [{"device_id": int(key), "status": 1, "disabled": 0, "ignore": 0, "display": fields["hostname"],
                    **fields}
                   for key, (fields, _, _) in NETWORK.items()]

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.headers.get("X-Auth-Token") != TOKEN:
                    return self.reply(401, {})
                path = urlsplit(self.path).path
                if path == "/api/v0/devices":
                    return self.reply(200, {"status": "ok", "devices": devices, "count": len(devices)})
                if path in ("/api/v0/resources/links", "/api/v0/services", "/api/v0/alerts"):
                    return self.reply(200, {"status": "ok", path.rsplit("/", 1)[1]: []})
                parts = path.split("/")
                if len(parts) == 6 and parts[4] in NETWORK:
                    _, ports, addresses = NETWORK[parts[4]]
                    if parts[5] == "ports":
                        return self.reply(200, {"status": "ok", "ports": ports})
                    if parts[5] == "ip":
                        return self.reply(200, {"status": "ok", "addresses": [
                            {"ipv4_address": address, "ipv4_prefixlen": 24, "port_id": port}
                            for address, port in addresses]})
                return self.reply(404, {"status": "error"})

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

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class VCenter(FakeVCenter):
    """The vCenter beside it: the camera VM running (its guest sees its NIC and address), the NVR VM powered off,
    and the two hypervisors by their own names."""

    def __init__(self):
        super().__init__()
        self.hosts = [{"host": "host-1", "name": "hv-a.example.net", "connection_state": "CONNECTED",
                       "power_state": "POWERED_ON"},
                      {"host": "host-2", "name": "hv-b.example.net", "connection_state": "CONNECTED",
                       "power_state": "POWERED_ON"}]
        # A host's summary as vCenter 8.0 U3's VI/JSON API answers it (GET, the session vCenter's sign-in opened);
        # none until a test gives one, so the hosts are known by their names only (an older vCenter answers 404).
        self.summaries: dict[str, dict] = {}
        handler = self.server.RequestHandlerClass
        original = handler.do_GET
        outer = self

        def do_GET(request):
            path = urlsplit(request.path).path
            if path == "/api/vcenter/host":
                return request.reply(200, outer.hosts)
            if path.startswith("/sdk/vim25/8.0.3.0/HostSystem/") and path.endswith("/summary"):
                found = outer.summaries.get(path.split("/")[5])
                return request.reply(200, found) if found else request.reply(404, {})
            return original(request)

        handler.do_GET = do_GET


def _summary(vendor, model, uuid, tag):
    """A host summary's hardware part as VI/JSON gives it: the service tag is one of several identifying values,
    told apart by their label (a Dell's "Serial number tag" holds no serial)."""

    def info(label, value):
        return {"_typeName": "HostSystemIdentificationInfo", "identifierValue": value,
                "identifierType": {"_typeName": "ElementDescription", "label": label, "summary": label + " of it",
                                   "key": label.replace(" ", "")}}

    return {"_typeName": "HostListSummary",
            "hardware": {"vendor": vendor, "model": model, "uuid": uuid, "memorySize": 64 * 1024 ** 3,
                         "numCpuCores": 16,
                         "otherIdentifyingInfo": [info("Asset Tag", ""), info("Service tag", tag),
                                                  info("Serial number tag", "14[1]"), info("OEM specific string",
                                                                                            "Dell System")]},
            "config": {"product": {"fullName": "VMware ESXi 8.0.3 build-1"}},
            "runtime": {"inMaintenanceMode": False, "bootTime": "2026-12-01T10:00:00Z"}}


class ShadowTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(Path(self.temporary.name) / "home")})
        self.environment.start()
        self.monitor, self.vcenter = FakeMonitor(), VCenter()
        self.store = Store.open(database_path())
        sync.set_tracking(self.store, True)
        memory = Memory(self.store, agent="codex")
        add_system(self.store, memory, "CameraApp", [("CameraApp records the cameras.", "about")], kind="software",
                   aliases=["camera-box", "192.0.2.38"])
        add_system(self.store, memory, "Storage Vendor", [("The storage vendor's boxes.", "about")], kind="device",
                   aliases=["nas-1", "nvr-vm"])

    def tearDown(self):
        self.store.close()
        self.monitor.close()
        self.vcenter.close()
        self.environment.stop()
        self.temporary.cleanup()

    def link_monitor(self):
        item = sources.add("librenms", self.monitor.url, "Lab LibreNMS")
        sources.set_credential(item["id"], TOKEN)
        sources.set_scope(item["id"], "lab")
        self.assertIsNone(sources.set_plan(self.store, item["id"], librenms.CONNECTOR.suggested_plan()).error)
        return item

    def link_vcenter(self, *, scope="lab", review=True):
        item = sources.add("http", self.vcenter.url, "Lab vCenter", {"type": "none"})
        sources.set_plan(self.store, item["id"], json.loads(RECIPE.read_text(encoding="utf-8")))
        if scope:
            sources.set_scope(item["id"], scope)
        if review:
            sources.review_identifiers(item["id"], accept=True)
        self.assertIsNone(sources.poll_one(self.store, sources.link(item["id"])).error)   # the heartbeat says so
        return item

    def names(self, found, section):
        return [sorted(entry["records"]) for entry in found[section]]

    def test_the_four_cases_whichever_source_polls_first(self):
        results = []
        for order in ("monitor first", "vcenter first"):
            with self.subTest(order=order):
                if order == "vcenter first":
                    self.tearDown()
                    self.setUp()
                    self.link_vcenter()
                    self.link_monitor()
                else:
                    self.link_monitor()
                    self.link_vcenter()
                found = resolve.resolve(self.store)
                # The camera VM is one machine, joined on its MAC carrying its address in both sources...
                self.assertEqual([["camera-box (vCenter)", "camera-box.example.net (LibreNMS)"]], self.names(found, "joins"))
                self.assertIn("MAC 00:50:56:00:00:38 carrying 192.0.2.38 in both sources",
                              found["joins"][0]["because"])
                # ...and the camera software that names it is not that machine.
                distinct = {(entry["system"], tuple(sorted(entry["records"]))) for entry in found["kept_distinct"]}
                self.assertIn(("CameraApp", ("camera-box (vCenter)", "camera-box.example.net (LibreNMS)")), distinct)
                # The NAS and the NVR VM both fit the vendor's system: neither is attached to it.
                conflicts = {tuple(sorted(entry["records"])): entry["reason"] for entry in found["conflicts"]}
                self.assertTrue(any("nas-1.example.net (LibreNMS)" in records and "Storage Vendor" in reason
                                    for records, reason in conflicts.items()))
                self.assertFalse([entry for entry in found["attached"] if entry["system"] == "Storage Vendor"])
                # The powered-off NVR VM and its LibreNMS record share only their name and a MAC: one row, marked
                # as matched by name, not proven.
                self.assertIn(["nvr-vm (vCenter)", "nvr-vm.example.net (LibreNMS)"], self.names(found, "matched"))
                self.assertNotIn(["nvr-vm (vCenter)", "nvr-vm.example.net (LibreNMS)"], self.names(found, "joins"))
                # The hypervisor whose reported name is the other one's is never joined or suggested by name.
                every = json.dumps(found["joins"] + found["matched"] + found["suggestions"])
                self.assertNotIn("hv-a.example.net (LibreNMS)", every)
                self.assertIn(("hv-a.example.net (LibreNMS)",), conflicts)
                # A management card sharing its host's service tag joins nothing.
                self.assertNotIn("SVCTAGA", every)
                self.assertEqual(0, len([entry for entry in found["joins"] if "hv" in json.dumps(entry)]))
                results.append({key: sorted(json.dumps(entry, sort_keys=True) for entry in value)
                                for key, value in found.items()
                                if key in ("joins", "matched", "attached", "conflicts", "kept_distinct")})
        self.assertEqual(results[0], results[1])

    def test_without_a_shared_scope_or_a_review_a_mac_pair_proves_nothing_and_names_only_suggest(self):
        self.link_monitor()
        item = self.link_vcenter(scope="", review=False)

        def camera(found):
            return next(entry for entry in found["suggestions"]
                        if "camera-box.example.net (LibreNMS)" in entry["records"] + entry.get("with", []))

        found = resolve.resolve(self.store)
        self.assertEqual([], found["joins"] + found["matched"])
        self.assertTrue(any("not reviewed" in reason for reason in camera(found)["evidence"]))
        sources.review_identifiers(item["id"], accept=True)
        sources.poll_one(self.store, sources.link(item["id"]))
        found = resolve.resolve(self.store)
        self.assertEqual([], found["joins"] + found["matched"])
        # The same name in two networks is not the same machine: without one mapped scope it is only a suggestion.
        self.assertTrue(any("network scope" in reason for reason in camera(found)["evidence"]))

    def test_a_cloned_mac_joins_nothing_and_nothing_is_written(self):
        self.vcenter.vms["vm-3"] = json.loads(json.dumps(self.vcenter.vms["vm-1"]))
        self.vcenter.vms["vm-3"].update(vm="vm-3", name="camera-clone")
        self.link_monitor()
        self.link_vcenter()
        before = self.store.connection.execute("SELECT COUNT(*) FROM changes").fetchone()[0]
        found = resolve.resolve(self.store)
        self.assertEqual([], found["joins"])
        self.assertEqual(before, self.store.connection.execute("SELECT COUNT(*) FROM changes").fetchone()[0])
        self.assertIn("Nothing was changed.", resolve.describe(found))

    def test_a_group_whose_members_contradict_stays_apart(self):
        self.link_monitor()
        self.link_vcenter()
        camera = {row["link_id"]: row for row in identity.bindings(self.store) if row["native_key"] in ("1", "vm-1")}
        librenms_binding = next(row for link, row in camera.items() if row["native_key"] == "1")
        vcenter_binding = next(row for link, row in camera.items() if row["native_key"] == "vm-1")
        now = "2026-12-15T12:00:00Z"
        with self.store.transaction():
            # The LibreNMS record says a different SMBIOS UUID than vCenter's: the MAC pair is not enough.
            identity._upsert(self.store, "identifiers", {
                "id": "idf-test", "binding_id": librenms_binding["id"], "type": "smbios_uuid",
                "value": "42000000-1111-2222-3333-000000000000", "carried": "", "part": "",
                "first_seen_at": now, "gone_at": None, "updated_at": now})
        found = resolve.resolve(self.store)
        self.assertEqual([], found["joins"])
        self.assertTrue(any("different smbios uuids" in entry["reason"] for entry in found["conflicts"]))
        with self.store.transaction():
            self.store.connection.execute("DELETE FROM identifiers WHERE id = 'idf-test'")
            identity._upsert(self.store, "assertions", {
                "id": "as-test", "kind": "not_same_as", "subject": librenms_binding["id"],
                "object": vcenter_binding["id"], "by_whom": "test", "reason": "", "evidence": "[]",
                "created_at": now, "withdrawn_at": None, "updated_at": now})
        found = resolve.resolve(self.store)
        self.assertEqual([], found["joins"])
        # Said not to be the same: never one row, and never offered again.
        every = json.dumps(found["joins"] + found["matched"] + found["suggestions"])
        self.assertNotIn("camera-box.example.net (LibreNMS)", every)

    def test_a_host_serial_from_vcenter_joins_its_monitor_record_despite_its_idrac_and_crossed_names(self):
        # vCenter reads each ESXi host's service tag. The monitor reports the same tag on the host and on its
        # management card: the card only reports its host's tag, so the tag is still the host's identity.
        self.vcenter.summaries = {
            "host-1": _summary("Dell Inc.", "PowerEdge R430", "4c4c4544-0000-0000-0000-00000000000a", "SVCTAGA"),
            "host-2": _summary("Dell Inc.", "DD3300", "4c4c4544-0000-0000-0000-00000000000b", "SVCTAGB")}
        self.link_monitor()
        self.link_vcenter()
        found = resolve.resolve(self.store)
        joins = self.names(found, "joins")
        # The hypervisor whose reported name is the other one's is joined on proof, not by name.
        self.assertIn(["hv-a.example.net (LibreNMS)", "hv-a.example.net (vCenter)"], joins)
        self.assertIn(["hv-b.example.net (LibreNMS)", "hv-b.example.net (vCenter)"], joins)
        hv_a = next(entry for entry in found["joins"] if "hv-a.example.net (vCenter)" in entry["records"])
        self.assertTrue(any("SVCTAGA" in reason for reason in hv_a["because"]))
        # The management card stays its own row.
        self.assertNotIn("hv-a-mgmt.example.net (LibreNMS)", json.dumps(found["joins"] + found["matched"]))
        # And the host's page shows what vCenter read about the hardware.
        host = next(row for row in self.store.observations() if row["name"] == "hv-a.example.net"
                    and (row.get("data") or {}).get("fields", {}).get("type") == "VMware ESXi host")
        self.assertEqual(("SVCTAGA", "PowerEdge R430", "VMware ESXi 8.0.3 build-1"),
                         tuple(host["data"]["fields"].get(key) for key in ("serial", "model", "os")))

    def test_a_serial_two_machines_of_one_source_share_is_still_a_clone(self):
        # Two hosts (neither a management card) reporting one tag prove nothing, whatever vCenter says.
        NETWORK["6"][0]["serial"] = "SVCTAGA"
        try:
            self.monitor.close()
            self.monitor = FakeMonitor()
            self.vcenter.summaries = {
                "host-1": _summary("Dell Inc.", "PowerEdge R430", "4c4c4544-0000-0000-0000-00000000000a", "SVCTAGA")}
            self.link_monitor()
            self.link_vcenter()
            found = resolve.resolve(self.store)
        finally:
            NETWORK["6"][0]["serial"] = "SVCTAGB"
        self.assertFalse([entry for entry in found["joins"] if any("SVCTAGA" in reason for reason in entry["because"])])

    def test_provisional_ids_come_from_the_first_binding_and_repeat(self):
        self.link_monitor()
        self.link_vcenter()
        first = {tuple(entry["records"]): entry["id"] for entry in resolve.resolve(self.store)["provisional"]}
        second = {tuple(entry["records"]): entry["id"] for entry in resolve.resolve(self.store)["provisional"]}
        self.assertEqual(first, second)
        self.assertTrue(all(value.startswith("sys-") and len(value) == 16 for value in first.values()))


if __name__ == "__main__":
    unittest.main()
