"""Recipes: any HTTP API linked without code. Fake JSON (paged projects), XML (a firewall manager) and text
(configuration backups) servers are read, checked, kept safe and shown, and a partial poll changes nothing."""

import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from test_app import AppTestCase
from test_sources import add_system

from knowitall2 import sources, sync
from knowitall2.mcp_server import _sources
from knowitall2.memory import Memory, MemoryInputError
from knowitall2.paths import database_path
from knowitall2.sources import recipe
from knowitall2.sources.http import SourceError
from knowitall2.store import Store

TOKEN = "fake-token-not-real"
KEY = "fake-key-not-real"
CANARIES = ("CANARYRUNNER", "CANARYHASH", "CANARYCOMM", "CANARYKEY", "CANARYPW", "CANARYPEM", "CANARYTACACS",
            "3082022B")

CONFIG = """!
version 17.6
hostname {name}
!
enable secret 5 $1$CANARYHASH
username admin privilege 15 password 7 CANARYPW
!
vlan 10
 name Users
vlan 20
 name Printers
!
interface GigabitEthernet1/0/1
 description to printer
 switchport mode access
 switchport access vlan 20
!
interface GigabitEthernet1/0/2
 description uplink
 switchport mode trunk
!
interface Vlan10
 ip address 192.0.2.{last} 255.255.255.0
!
snmp-server community CANARYCOMM RO
tacacs-server host 192.0.2.250 key CANARYTACACS
crypto pki certificate chain TP-self-signed
 certificate self-signed 01
  3082022B 30820194 A0030201 02020101
  quit
-----BEGIN RSA PRIVATE KEY-----
CANARYPEM
-----END RSA PRIVATE KEY-----
ip name-server 192.0.2.53
end
"""


class FakeServers:
    """One server answering like a paged JSON API, an XML firewall manager and a configuration backup server."""

    def __init__(self):
        self.projects = [
            {"id": 1, "name": "app-one", "path_with_namespace": "team/app-one", "default_branch": "main",
             "web_url": "https://code.example.net/team/app-one", "last_activity_at": "2026-12-01T10:00:00Z",
             "runners_token": "CANARYRUNNER", "topics": ["web", "api"]},
            {"id": 2, "name": "app-two", "path_with_namespace": "team/app-two", "default_branch": "main",
             "web_url": "https://code.example.net/team/app-two", "last_activity_at": "2026-12-02T10:00:00Z"},
            {"id": 3, "name": "net-configs", "path_with_namespace": "net/net-configs", "default_branch": "master",
             "web_url": "https://code.example.net/net/net-configs", "last_activity_at": "2026-12-03T10:00:00Z"},
        ]
        self.fail_page = None
        self.unavailable_pipeline = None
        self.shape_page = None
        self.link_elsewhere = False
        self.link_relative = False
        self.nodes = [{"name": "sw1", "ip": "192.0.2.21", "model": "ios", "group": "site-a", "status": "success",
                       "time": "2026-12-12 10:00:00 UTC"},
                      {"name": "sw1", "ip": "192.0.2.31", "model": "ios", "group": "site-b", "status": "success",
                       "time": "2026-12-12 10:01:00 UTC"},
                      {"name": "core-sw", "ip": "192.0.2.41", "model": "ios", "group": "site-a", "status": "success",
                       "time": "2026-12-12 10:02:00 UTC"}]
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.requests.append(("GET", self.path))
                parts = urlsplit(self.path)
                path, query = parts.path, {key: value[0] for key, value in parse_qs(parts.query).items()}
                if path.startswith("/code/"):
                    if self.headers.get("PRIVATE-TOKEN") != TOKEN:
                        return self.json(401, {"message": "401 Unauthorized"})
                    return outer.code(self, path[len("/code"):], query)
                if path == "/fw/api/":
                    if query.get("key") != KEY:
                        return self.text(403, "<response status='error'><msg>Invalid credential</msg></response>",
                                         "application/xml")
                    return outer.firewall(self, query)
                if path == "/backup/nodes.json":
                    return self.json(200, outer.nodes)
                if path.startswith("/backup/node/fetch/"):
                    group, name = path.split("/")[-2:]
                    node = next((node for node in outer.nodes if node["group"] == group and node["name"] == name), None)
                    if node is None:
                        return self.text(404, "not found", "text/plain")
                    return self.text(200, CONFIG.format(name=name, last=node["ip"].split(".")[-1]), "text/plain")
                if path == "/slow/items":
                    time.sleep(4)
                    return self.json(200, [])
                if path == "/moved/items":
                    self.send_response(302)
                    self.send_header("Location", "https://elsewhere.example.net/items")
                    self.end_headers()
                    return None
                return self.json(404, {"message": "not found"})

            def do_POST(self):
                outer.requests.append(("POST", self.path))
                self.json(405, {})

            def json(self, status, body, headers=None):
                return self.text(status, json.dumps(body), "application/json", headers)

            def text(self, status, body, kind, headers=None):
                data = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)

        class Quiet(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass   # the slow test's reader is stopped mid-answer

        self.server = Quiet(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def code(self, handler, path, query):
        if path == "/api/v4/projects":
            page, size = int(query.get("page", 1)), int(query.get("per_page", 2))
            if self.fail_page == page:
                return handler.json(500, {"message": "boom"})
            if self.shape_page == page:
                return handler.json(200, {"message": "rate limited"})
            chunk = self.projects[(page - 1) * size:page * size]
            headers = {}
            if page * size < len(self.projects):
                target = (f"https://elsewhere.example.net/api/v4/projects?page={page + 1}" if self.link_elsewhere
                          else f"?page={page + 1}&per_page={size}" if self.link_relative
                          else f"{self.url}/code/api/v4/projects?page={page + 1}&per_page={size}")
                headers["Link"] = f'<{target}>; rel="next"'
            return handler.json(200, chunk, headers)
        if path == "/api/v4/echo":
            return handler.json(200, [{"id": 1, "note": f"you sent {TOKEN}"}])
        if path == "/api/v4/header-echo":
            return handler.json(200, [{"id": 1}], {"X-Note": f"you sent {TOKEN}"})
        if path == "/api/v4/nothing-yet":
            return handler.json(200, {"items": None})
        if path.startswith("/api/v4/projects/") and path.endswith("/pipelines"):
            project = int(path.split("/")[4])
            if project == self.unavailable_pipeline:
                return handler.json(503, {"error_type": "SERVICE_UNAVAILABLE"})
            return handler.json(200, [{"id": 100 + project, "status": "success" if project != 2 else "failed",
                                       "ref": "main", "updated_at": "2026-12-10T08:00:00Z"}])
        return handler.json(404, {"message": "404 Not Found"})

    def firewall(self, handler, query):
        command = query.get("cmd", "")
        if query.get("type") == "op" and command == "<show><devices><all/></devices></show>":
            body = """<response status="success"><result><devices>
              <entry name="0001"><serial>0001</serial><hostname>fw-a</hostname><ip-address>192.0.2.10</ip-address>
                <model>PA-3220</model><sw-version>11.1.2</sw-version><connected>yes</connected>
                <ha><state>active</state><peer-password>CANARYPW</peer-password></ha><password>CANARYPW</password></entry>
              <entry name="0002"><serial>0002</serial><hostname>fw-b</hostname><ip-address>192.0.2.11</ip-address>
                <model>PA-3220</model><sw-version>11.1.2</sw-version><connected>yes</connected>
                <ha><state>passive</state></ha></entry>
            </devices></result></response>"""
            return handler.text(200, body, "application/xml")
        if query.get("type") == "op" and command == "<show><interface>all</interface></show>":
            serial = query.get("target", "")
            body = f"""<response status="success"><result><ifnet>
              <entry><name>ethernet1/1</name><zone>outside</zone><ip>198.51.100.{serial[-1]}/24</ip></entry>
              <entry><name>ethernet1/2</name><zone>inside</zone><ip>192.0.2.{serial[-1]}/24</ip></entry>
            </ifnet></result></response>"""
            return handler.text(200, body, "application/xml")
        return handler.text(200, "<response status='error'><msg>unknown command</msg></response>", "application/xml")

    def close(self):
        self.server.shutdown()
        self.server.server_close()


PROJECTS = {
    "recipe": 1, "label": "Code server", "interval_minutes": 60,
    "requests": [
        {"name": "projects", "path": "/api/v4/projects", "params": {"per_page": "2"}, "format": "json",
         "items": "$", "pages": {"next": "link-header", "max": 10}},
        {"name": "pipeline", "for_each": "projects", "single": True, "path": "/api/v4/projects/{id}/pipelines",
         "params": {"per_page": "1"}, "format": "json", "items": "$"},
    ],
    "records": [
        {"set": "projects", "from": "projects", "kind": "project", "key": "{id}", "name": "{path_with_namespace}",
         "fields": {"web_address": "{web_url}"},
         "details": {"Default branch": "{default_branch}", "Last activity": "{last_activity_at|day}",
                     "Latest pipeline": "{pipeline.status} on {pipeline.ref}", "Topics": "{topics}",
                     "Runner token": "{runners_token}"}},
    ],
}

FIREWALLS = {
    "recipe": 1, "label": "Firewall manager",
    "requests": [
        {"name": "firewalls", "path": "/api/", "format": "xml", "items": "result/devices/entry",
         "params": {"type": "op", "cmd": "<show><devices><all/></devices></show>"},
         "expect": {"{@status}": ["success"]}},
        {"name": "interfaces", "for_each": "firewalls", "path": "/api/", "format": "xml",
         "items": "result/ifnet/entry",
         "params": {"type": "op", "cmd": "<show><interface>all</interface></show>", "target": "{serial}"}},
    ],
    "records": [
        {"set": "firewalls", "from": "firewalls", "kind": "device", "key": "{serial}", "name": "{hostname}",
         "fields": {"ip": "{ip-address}", "model": "{model}", "os": "PAN-OS {sw-version}", "serial": "{serial}",
                    "role": "{ha/state|map:active=HA active,passive=HA passive}"},
         "details": {"Connected": "{connected}", "Admin password": "{password}", "Interfaces": "{#interfaces}",
                     "HA": "{ha}"},
         "tables": [{"title": "Interfaces", "from": "interfaces",
                     "columns": {"Interface": "{name}", "Zone": "{zone}", "Address": "{ip}"}}]},
    ],
}

SWITCHES = {
    "recipe": 1, "label": "Config backups", "interval_minutes": 360,
    "requests": [
        {"name": "nodes", "path": "/nodes.json", "format": "json", "items": "$"},
        {"name": "config", "for_each": "nodes", "single": True, "path": "/node/fetch/{group}/{name}", "format": "text",
         "values": {"version": "^version (\\S+)", "hostname": "^hostname (\\S+)",
                    "dns": {"pattern": "^ip name-server (\\S+)", "all": True},
                    "vlans": {"pattern": "^vlan (\\d+)", "all": True},
                    "svi": "^ ip address (\\S+ \\S+)", "enable": "^enable (.+)"}},
        {"name": "ports", "for_each": "nodes", "path": "/node/fetch/{group}/{name}", "format": "text",
         "items": {"blocks": "^interface (?P<port>\\S+)"},
         "values": {"description": "^ description (.+)", "mode": "^ switchport mode (\\S+)",
                    "vlan": "^ switchport access vlan (\\d+)", "address": "^ ip address (.+)"}},
    ],
    "records": [
        {"set": "switches", "from": "nodes", "kind": "device", "key": "{group}/{name}", "name": "{name}",
         "site": "{group}", "match": {"names": ["{name}"], "addresses": ["{ip}"]},
         "fields": {"ip": "{ip}", "hostname": "{config.hostname}", "os": "{model} {config.version}",
                    "dns": "{config.dns}"},
         "details": {"VLANs": "{config.vlans}", "Backup": "{status} {time|day}", "Enable": "{config.enable}"},
         "tables": [{"title": "Interfaces", "from": "ports",
                     "columns": {"Port": "{port}", "Description": "{description}", "Mode": "{mode}",
                                 "VLAN": "{vlan}", "Address": "{address}"}}]},
    ],
}


class RecipeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(Path(self.temporary.name) / "home")})
        self.environment.start()
        self.fake = FakeServers()
        self.store = Store.open(database_path())
        sync.set_tracking(self.store, True)
        self.memory = Memory(self.store, agent="codex")

    def tearDown(self):
        self.store.close()
        self.fake.close()
        self.environment.stop()
        self.temporary.cleanup()

    def add(self, base, auth=None, secret=None, name="Fake"):
        item = sources.add("http", self.fake.url + base, name, auth)
        if secret:
            sources.set_credential(item["id"], secret)
        return item

    def changes(self):
        return self.store.connection.execute("SELECT COUNT(*) FROM changes WHERE tbl = 'observations'").fetchone()[0]

    def stored(self):
        return json.dumps([row for row in self.store.observations()], default=str)

    def assert_no_canary(self, text):
        for canary in CANARIES:
            self.assertNotIn(canary, text)

    # --- reading the three kinds of answer ---

    def test_a_paged_json_api_becomes_project_records(self):
        item = self.add("/code", {"type": "header", "name": "PRIVATE-TOKEN"}, TOKEN)
        looked = sources.probe(item["id"], "/api/v4/projects", params={"per_page": "2"}, show=["name", "runners_token"])
        self.assertTrue(looked["next_link_header"])
        self.assertIn("*.runners_token", looked["never_read"])
        self.assertFalse(any("runners_token" in line for line in looked["outline"]))
        self.assertEqual(["app-one", "app-two"], looked["samples"]["name"])
        self.assertEqual([], looked["samples"]["runners_token"])
        tested = sources.test(item["id"], PROJECTS)
        self.assertEqual(3, tested["records"])   # two pages of a test
        self.assertIn("projects.details.Runner token", tested["always_empty"])
        self.assertEqual([], self.store.observations())   # a test stores nothing
        report = sources.set_plan(self.store, item["id"], PROJECTS)
        self.assertEqual((3, {"project": 3}, 0), (report.devices, report.kinds, report.matched))
        rows = {row["name"]: row for row in self.store.observations()}
        details = rows["team/app-two"]["data"]["details"]
        self.assertEqual(("main", "2026-12-02", "failed on main"),
                         (details["Default branch"], details["Last activity"], details["Latest pipeline"]))
        self.assertEqual("web, api", rows["team/app-one"]["data"]["details"]["Topics"])
        self.assertEqual("project", rows["team/app-one"]["data"]["kind"])
        self.assert_no_canary(self.stored() + json.dumps(looked) + json.dumps(tested))
        self.assertTrue(all(method == "GET" for method, _ in self.fake.requests))
        self.assertNotIn(TOKEN, (sources.folder() / sources.LINKS_FILE).read_text(encoding="utf-8"))

    def test_an_xml_api_with_a_key_becomes_devices_with_tables_matched_to_known_systems(self):
        known = add_system(self.store, self.memory, "fw-a", [("fw-a is the edge firewall.", "about")], kind="device")
        item = self.add("/fw", {"type": "query", "name": "key"}, KEY)
        looked = sources.probe(item["id"], "/api/", form="xml", items="result/devices/entry", show=["hostname", "ha/state"],
                               params={"type": "op", "cmd": "<show><devices><all/></devices></show>"})
        self.assertEqual(["fw-a", "fw-b"], looked["samples"]["hostname"])
        self.assertTrue(any(path.endswith("/password") for path in looked["never_read"]))
        self.assertTrue(any(path.endswith("/peer-password") for path in looked["never_read"]))
        report = sources.set_plan(self.store, item["id"], FIREWALLS)
        self.assertEqual((2, 1), (report.devices, report.matched))
        rows = {row["name"]: row for row in self.store.observations()}
        self.assertEqual(known, rows["fw-a"]["system_id"])
        fields = rows["fw-a"]["data"]["fields"]
        self.assertEqual(("PAN-OS 11.1.2", "HA active", "PA-3220"), (fields["os"], fields["role"], fields["model"]))
        table = rows["fw-b"]["data"]["tables"]["t0"]
        self.assertEqual([["ethernet1/1", "outside", "198.51.100.2/24"], ["ethernet1/2", "inside", "192.0.2.2/24"]],
                         table["rows"])
        self.assertEqual("2", rows["fw-b"]["data"]["details"]["Interfaces"])
        self.assertNotIn("Admin password", rows["fw-a"]["data"]["details"])
        self.assertEqual("active", rows["fw-a"]["data"]["details"]["HA"])   # a parent never carries a secret child
        self.assert_no_canary(self.stored() + json.dumps(looked))
        self.assertNotIn(KEY, self.stored())
        text = self.memory.recall("fw-a")
        self.assertIn("Firewall manager reports fw-a", text)
        self.assertIn("PAN-OS 11.1.2", text)

    def test_configuration_text_is_reduced_to_facts_and_never_kept(self):
        known = add_system(self.store, self.memory, "core-sw", [("core-sw is the core switch.", "about")], kind="device")
        add_system(self.store, self.memory, "sw1", [("sw1 is a lab switch.", "about")], kind="device")
        item = self.add("/backup")
        looked = sources.probe(item["id"], "/node/fetch/site-a/sw1", form="text")
        self.assertIn("hostname sw1", looked["text"])
        self.assert_no_canary(json.dumps(looked))
        report = sources.set_plan(self.store, item["id"], SWITCHES)
        self.assertEqual((3, 1), (report.devices, report.matched))
        rows = {(row["data"].get("site"), row["name"]): row for row in self.store.observations()}
        core = rows[("site-a", "core-sw")]
        self.assertEqual(known, core["system_id"])
        # The same name at two sites matches neither to the known sw1.
        self.assertIsNone(rows[("site-a", "sw1")]["system_id"])
        self.assertIsNone(rows[("site-b", "sw1")]["system_id"])
        fields = core["data"]["fields"]
        self.assertEqual(("core-sw", "ios 17.6", "192.0.2.53"), (fields["hostname"], fields["os"], fields["dns"]))
        self.assertEqual("10, 20", core["data"]["details"]["VLANs"])
        self.assertNotIn("Enable", core["data"]["details"])
        ports = core["data"]["tables"]["t0"]["rows"]
        self.assertEqual(["GigabitEthernet1/0/1", "to printer", "access", "20", ""], ports[0])
        self.assertEqual(["Vlan10", "", "", "", "192.0.2.41 255.255.255.0"], ports[2])
        self.assert_no_canary(self.stored())

        before = self.changes()
        again = sources.poll_one(self.store, sources.link(item["id"]))
        self.assertEqual((3, 0, 0), (again.devices, again.added, again.changed))
        self.assertEqual(before, self.changes())   # an unchanged poll sends nothing to sync

    # --- a poll that does not finish changes nothing ---

    def test_a_failure_on_a_later_page_keeps_every_record(self):
        item = self.add("/code", {"type": "header", "name": "PRIVATE-TOKEN"}, TOKEN)
        sources.set_plan(self.store, item["id"], PROJECTS)
        before = self.changes()
        self.fake.fail_page = 2
        report = sources.poll_one(self.store, sources.link(item["id"]))
        self.assertIn("500", report.error)
        self.assertIn("nothing was changed", report.describe())
        self.assertEqual(before, self.changes())
        self.assertTrue(all(not row["gone_at"] for row in self.store.observations()))
        self.assertFalse(sources.status()[item["id"]]["ok"])

    def test_a_later_page_that_is_not_a_list_keeps_every_record(self):
        item = self.add("/code", {"type": "header", "name": "PRIVATE-TOKEN"}, TOKEN)
        sources.set_plan(self.store, item["id"], PROJECTS)
        before = self.changes()
        self.fake.shape_page = 2
        report = sources.poll_one(self.store, sources.link(item["id"]))
        self.assertIn("no value for {id}", report.error)
        self.assertEqual(before, self.changes())
        self.assertTrue(all(not row["gone_at"] for row in self.store.observations()))

    def test_a_missing_items_path_or_an_ignored_page_number_fails_instead_of_emptying(self):
        item = self.add("/fw", {"type": "query", "name": "key"}, KEY)
        wrong = json.loads(json.dumps(FIREWALLS))
        del wrong["requests"][0]["expect"]
        wrong["requests"][0]["params"]["cmd"] = "<show><nothing/></show>"
        wrong["requests"] = wrong["requests"][:1]
        wrong["records"][0]["tables"] = []
        with self.assertRaises(SourceError) as caught:
            sources.set_plan(self.store, item["id"], wrong)
        self.assertIn("has no 'result/devices'", str(caught.exception))
        code = self.add("/code", {"type": "header", "name": "PRIVATE-TOKEN"}, TOKEN)
        ignored = json.loads(json.dumps(PROJECTS))
        ignored["requests"][0]["pages"] = {"param": "start", "max": 5}
        with self.assertRaises(SourceError) as caught:
            sources.set_plan(self.store, code["id"], ignored)
        self.assertIn("same page twice", str(caught.exception))
        self.assertEqual([], self.store.observations())

    def test_relative_next_links_and_record_sets_from_follow_ups(self):
        self.fake.link_relative = True
        item = self.add("/code", {"type": "header", "name": "PRIVATE-TOKEN"}, TOKEN)
        self.assertEqual(3, sources.set_plan(self.store, item["id"], PROJECTS).devices)
        backups = self.add("/backup")
        plan = json.loads(json.dumps(SWITCHES))
        plan["records"].append({"set": "ports", "from": "ports", "kind": "other", "site": "{parent.group}",
                                "key": "{parent.group}/{parent.name}/{port}", "name": "{parent.name} {port}",
                                "details": {"Mode": "{mode}"}})
        report = sources.set_plan(self.store, backups["id"], plan)
        self.assertEqual({"device": 3, "other": 9}, report.kinds)
        ports = [row for row in self.store.observations() if row["data"].get("kind") == "other"]
        self.assertIn("core-sw GigabitEthernet1/0/2", [row["name"] for row in ports])

    def test_an_answer_that_repeats_the_credential_is_not_used(self):
        item = self.add("/code", {"type": "header", "name": "PRIVATE-TOKEN"}, TOKEN)
        plan = {"recipe": 1, "label": "Echo", "requests": [{"name": "notes", "path": "/api/v4/echo", "format": "json"}],
                "records": [{"set": "notes", "from": "notes", "key": "{id}", "name": "note",
                             "details": {"Note": "{note}"}}]}
        for attempt in (lambda: sources.test(item["id"], plan), lambda: sources.set_plan(self.store, item["id"], plan)):
            with self.assertRaises(SourceError) as caught:
                attempt()
            self.assertIn("repeated the credential", str(caught.exception))
            self.assertNotIn(TOKEN, str(caught.exception))
        self.assertEqual([], self.store.observations())

    def test_a_renamed_record_is_stored_under_its_new_name(self):
        item = self.add("/code", {"type": "header", "name": "PRIVATE-TOKEN"}, TOKEN)
        sources.set_plan(self.store, item["id"], PROJECTS)
        self.fake.projects[0]["path_with_namespace"] = "team/app-renamed"
        report = sources.poll_one(self.store, sources.link(item["id"]))
        self.assertEqual(1, report.changed)
        self.assertIn("team/app-renamed", [row["name"] for row in self.store.observations()])

    def test_the_poll_lock_is_held_by_one_process_and_freed_when_it_ends(self):
        import subprocess
        import sys

        holder = ("import sys, time; sys.path.insert(0, sys.argv[1]); from knowitall2 import sources; "
                  "lock = sources._Lock().__enter__(); print('held' if lock.held else 'busy', flush=True); "
                  "time.sleep(float(sys.argv[2]))")
        source = str(Path(sources.__file__).resolve().parents[2])
        running = subprocess.Popen([sys.executable, "-c", holder, source, "30"], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual("held", running.stdout.readline().strip())
            with sources._Lock() as lock:
                self.assertFalse(lock.held)   # its owner is running
            running.kill()   # ended without releasing anything
            running.wait()
            with sources._Lock() as lock:
                self.assertTrue(lock.held)
                with sources._Lock() as second:
                    self.assertFalse(second.held)   # and only one holder at a time
        finally:
            if running.poll() is None:
                running.kill()
            running.stdout.close()

    def test_a_plan_queued_during_a_poll_waits_for_the_next_one(self):
        item = self.add("/code", {"type": "header", "name": "PRIVATE-TOKEN"}, TOKEN)
        sources.queue_plan(item["id"], PROJECTS)
        first = sources.link(item["id"])
        later = json.loads(json.dumps(PROJECTS))
        later["label"] = "Code server, later"
        sources.queue_plan(item["id"], later)   # queued while the first is read
        with sources._Lock():
            report = sources._poll(self.store, first, plan=first["pending_plan"], pending=first["pending_id"])
        self.assertIsNone(report.error)
        found = sources.link(item["id"])
        self.assertEqual(("Code server", "Code server, later"),
                         (found["plan"]["label"], found["pending_plan"]["label"]))
        [report] = sources.poll_due(self.store)
        self.assertEqual("Code server, later", sources.link(item["id"])["plan"]["label"])
        self.assertIsNone(sources.link(item["id"]).get("pending_plan"))

    def test_a_new_plan_whose_records_cannot_be_stored_is_not_saved(self):
        item = self.add("/code", {"type": "header", "name": "PRIVATE-TOKEN"}, TOKEN)
        with mock.patch.object(sources, "_persist", side_effect=SourceError("the database is busy")):
            with self.assertRaises(SourceError) as caught:
                sources.set_plan(self.store, item["id"], PROJECTS)
        self.assertIn("not saved", str(caught.exception))
        self.assertIsNone(sources.link(item["id"])["plan"])

    def test_null_and_single_values_are_not_empty_lists(self):
        item = self.add("/code", {"type": "header", "name": "PRIVATE-TOKEN"}, TOKEN)
        plan = {"recipe": 1, "label": "Nothing",
                "requests": [{"name": "things", "path": "/api/v4/nothing-yet", "format": "json", "items": "items"}],
                "records": [{"set": "things", "from": "things", "key": "{id}", "name": "{id}"}]}
        with self.assertRaises(SourceError) as caught:
            sources.set_plan(self.store, item["id"], plan)
        self.assertIn("null_ok", str(caught.exception))
        plan["requests"][0]["null_ok"] = True
        self.assertEqual(0, sources.set_plan(self.store, item["id"], plan).devices)
        with self.assertRaises(SourceError):
            recipe._json_items({"count": 3}, "count")
        with self.assertRaises(SourceError):
            recipe._json_items({"nodes": 5}, "nodes.*")

    def test_a_nested_list_missing_in_one_place_fails_instead_of_shrinking(self):
        document = {"sites": {"a": {"nodes": [{"id": 1}]}, "b": {"name": "b, with no nodes"}}}
        with self.assertRaises(SourceError) as caught:
            recipe._json_items(document, "sites.*.nodes.*")
        self.assertIn("sites.*.nodes", str(caught.exception))
        self.assertEqual(1, len(recipe._json_items({"sites": {"a": {"nodes": [{"id": 1}]}, "b": {"nodes": None}}},
                                                   "sites.*.nodes.*", null_ok=True)))
        with self.assertRaises(SourceError) as caught:
            recipe.check({**PROJECTS, "requests": [{**PROJECTS["requests"][0], "null_ok": "false"}]})
        self.assertIn("true or false", str(caught.exception))

    def test_a_plan_that_cannot_be_saved_changes_nothing(self):
        item = self.add("/code", {"type": "header", "name": "PRIVATE-TOKEN"}, TOKEN)
        original = sources._update

        def failing(link_id, **changes):
            if "plan" in changes:
                raise OSError("disk full")
            return original(link_id, **changes)

        with mock.patch.object(sources, "_update", side_effect=failing):
            with self.assertRaises(SourceError) as caught:
                sources.set_plan(self.store, item["id"], PROJECTS)
        self.assertIn("nothing was changed", str(caught.exception))
        self.assertEqual([], self.store.observations())
        self.assertIsNone(sources.link(item["id"])["plan"])

    def test_a_link_from_the_command_line_replaces_a_plan_queued_before_it(self):
        item = self.add("/code", {"type": "header", "name": "PRIVATE-TOKEN"}, TOKEN)
        older = json.loads(json.dumps(PROJECTS))
        older["label"] = "Queued earlier"
        sources.queue_plan(item["id"], older)
        sources.set_plan(self.store, item["id"], PROJECTS)
        found = sources.link(item["id"])
        self.assertEqual("Code server", found["plan"]["label"])
        self.assertIsNone(found.get("pending_plan"))
        self.assertEqual([], sources.due())

    def test_a_follow_up_may_name_statuses_that_mean_nothing_for_that_item(self):
        item = self.add("/code", {"type": "header", "name": "PRIVATE-TOKEN"}, TOKEN)
        self.fake.unavailable_pipeline = 2
        with self.assertRaises(SourceError) as caught:
            sources.set_plan(self.store, item["id"], PROJECTS)
        self.assertIn("503", str(caught.exception))
        tolerant = json.loads(json.dumps(PROJECTS))
        tolerant["requests"][1]["missing_ok"] = [404, 503]
        self.assertEqual(3, sources.set_plan(self.store, item["id"], tolerant).devices)
        rows = {row["name"]: row["data"]["details"] for row in self.store.observations()}
        self.assertNotIn("Latest pipeline", rows["team/app-two"])
        self.assertIn("Latest pipeline", rows["team/app-one"])
        for bad, words in (([401], "never an empty answer"), ([200], "from 400 to 599"), ("503", "list of statuses")):
            with self.subTest(bad=bad):
                broken = json.loads(json.dumps(PROJECTS))
                broken["requests"][1]["missing_ok"] = bad
                with self.assertRaises(SourceError) as caught:
                    recipe.check(broken)
                self.assertIn(words, str(caught.exception))
        first = json.loads(json.dumps(PROJECTS))
        first["requests"][0]["missing_ok"] = [503]
        with self.assertRaises(SourceError) as caught:
            recipe.check(first)
        self.assertIn("only for a follow-up", str(caught.exception))

    def test_a_key_with_a_missing_part_is_no_key(self):
        renderer = recipe.Renderer()
        item = recipe.Item("json", {"name": "sw1"})
        self.assertEqual("", renderer.complete(item, ["{group}/{name}"]))
        self.assertEqual("sw1", renderer.complete(item, ["{group}/{name}", "{name}"]))
        self.assertEqual("/sw1", renderer.render(item, ["{group}/{name}"]))   # what a key must never be

    def test_secrets_are_refused_in_every_form_an_answer_carries_them(self):
        from knowitall2.sources.http import HttpClient

        with self.assertRaises(SourceError):
            recipe.parse("xml", b"<password><value>x</value></password>", {"items": "$"})
        secret = 'ab"cd/ef+gh'
        client = HttpClient(self.fake.url, auth={"type": "header", "name": "X-Key"}, secret=secret)
        for body in ('{"echo": "ab\\"cd/ef+gh"}', "next=ab%22cd%2Fef%2Bgh", "q=ab%22cd%2Fef%2Bgh", "plain ab\"cd/ef+gh",
                     '{"echo": "\\u0061b\\u0022cd\\/ef\\u002bgh"}', "<x a='ab&quot;cd/ef+gh'/>"):
            with self.subTest(body=body):
                with self.assertRaises(SourceError):
                    client._refuse_echo(body.encode("utf-8"))
        client._refuse_echo(b'{"fine": "nothing here"}')

    def test_requests_cannot_climb_out_of_the_linked_address(self):
        from knowitall2.sources.http import HttpClient

        client = HttpClient(self.fake.url + "/backup")
        for path in ("/backup/../code/api", "/backup/%2e%2e/code", "/code/api"):
            with self.assertRaises(SourceError):
                client._scoped(path)
        self.assertEqual("/backup/nodes.json", client._scoped("/backup/nodes.json"))
        with self.assertRaises(SourceError):
            client.check_target("../code/api/v4/projects", current="/backup/nodes.json")

    def test_a_plan_whose_first_poll_fails_is_not_saved(self):
        item = self.add("/code", {"type": "header", "name": "PRIVATE-TOKEN"}, TOKEN)
        broken = json.loads(json.dumps(PROJECTS))
        broken["requests"][0]["path"] = "/api/v4/nothing"
        with self.assertRaises(SourceError) as caught:
            sources.set_plan(self.store, item["id"], broken)
        self.assertIn("not saved", str(caught.exception))
        self.assertIsNone(sources.link(item["id"])["plan"])
        sources.set_plan(self.store, item["id"], PROJECTS)
        with self.assertRaises(SourceError):
            sources.set_plan(self.store, item["id"], broken)
        self.assertEqual("Code server", sources.link(item["id"])["plan"]["label"])
        self.assertTrue(sources.status()[item["id"]]["ok"])

    def test_a_slow_source_is_stopped_at_its_deadline(self):
        item = self.add("/slow")
        plan = {"recipe": 1, "label": "Slow", "requests": [{"name": "items", "path": "/items", "format": "json"}],
                "records": [{"set": "items", "from": "items", "key": "{id}", "name": "{id}"}]}
        with mock.patch.object(recipe.HttpConnector, "deadline_minutes", return_value=0.02):
            started = time.monotonic()
            with self.assertRaises(SourceError) as caught:
                sources.set_plan(self.store, item["id"], plan)
        self.assertLess(time.monotonic() - started, 4)
        self.assertIn("stopped and nothing was changed", str(caught.exception))

    def test_redirects_and_next_links_to_other_servers_are_not_followed(self):
        moved = self.add("/moved")
        plan = {"recipe": 1, "label": "Moved", "requests": [{"name": "items", "path": "/items", "format": "json"}],
                "records": [{"set": "items", "from": "items", "key": "{id}", "name": "{id}"}]}
        with self.assertRaises(SourceError) as caught:
            sources.set_plan(self.store, moved["id"], plan)
        self.assertIn("redirect", str(caught.exception))
        item = self.add("/code", {"type": "header", "name": "PRIVATE-TOKEN"}, TOKEN)
        self.fake.link_elsewhere = True
        with self.assertRaises(SourceError) as caught:
            sources.set_plan(self.store, item["id"], PROJECTS)
        self.assertIn("another server", str(caught.exception))
        self.assertFalse(any("elsewhere" in path for _, path in self.fake.requests))

    def test_duplicate_keys_fail_the_poll(self):
        item = self.add("/backup")
        plan = json.loads(json.dumps(SWITCHES))
        plan["records"][0]["key"] = "{name}"
        with self.assertRaises(SourceError) as caught:
            sources.set_plan(self.store, item["id"], plan)
        self.assertIn("key 'sw1'", str(caught.exception))
        self.assertEqual([], self.store.observations())

    # --- what a recipe may say ---

    def test_recipes_are_checked_before_anything_runs(self):
        good = PROJECTS
        cases = [
            ({**good, "recipe": 2}, "recipe"),
            ({**good, "script": "x"}, "unknown keys"),
            ({**good, "requests": [{**good["requests"][0], "path": "https://other.example.net/x"}]}, "path"),
            ({**good, "requests": [{**good["requests"][0], "path": "/api/projects/delete"}]}, "delete"),
            ({**good, "requests": [{**good["requests"][0], "params": {"action": "set"}}]}, "only reads"),
            ({**good, "requests": [{**good["requests"][0], "params": {"cmd": "<request><restart><system/></restart>"
                                                                              "</request>"}}]}, "restart"),
            ({**good, "requests": [{"name": "x", "path": "/x", "format": "text",
                                    "values": {"bad": "(a+)+$"}}]}, "nests"),
            ({**good, "requests": [{**good["requests"][0], "format": "yaml"}]}, "format"),
            ({**good, "records": [{**good["records"][0], "fields": {"colour": "{x}"}}]}, "not Inventory fields"),
            ({**good, "records": [{**good["records"][0], "kind": "person"}]}, "kind"),
            ({**good, "records": [{**good["records"][0], "name": "{name|shout}"}]}, "unknown filter"),
            ({**good, "requests": [good["requests"][0], {**good["requests"][1], "for_each": "nothing"}]}, "earlier"),
            ({**good, "deadline_minutes": 120}, "deadline_minutes"),
        ]
        for plan, words in cases:
            with self.subTest(words=words):
                with self.assertRaises(SourceError) as caught:
                    recipe.check(plan)
                self.assertIn(words, str(caught.exception))
        recipe.check(good)
        recipe.check(FIREWALLS)
        recipe.check(SWITCHES)
        # A bounded repeat inside a group is fine: the usual IPv4 pattern.
        recipe.check({**good, "requests": [{"name": "x", "path": "/x", "format": "text",
                                            "values": {"ip": "((?:\\d{1,3}\\.){3}\\d{1,3})"}}],
                      "records": [{"set": "x", "from": "x", "key": "{ip}", "name": "{ip}"}]})

    def test_a_value_filled_in_from_an_item_cannot_turn_a_read_into_a_command(self):
        renderer_plan = recipe.check({
            "recipe": 1, "label": "X",
            "requests": [{"name": "a", "path": "/a", "format": "json"},
                         {"name": "b", "for_each": "a", "path": "/b", "format": "xml", "params": {"cmd": "{command}"}}],
            "records": [{"set": "a", "from": "a", "key": "{id}", "name": "{id}"}]})
        with self.assertRaises(SourceError):
            recipe.check_commands({"cmd": "<request><restart/></request>"})
        recipe.check_commands({"cmd": "<show><system><info/></system></show>"})
        self.assertEqual("b", renderer_plan["requests"][1]["name"])

    def test_the_agent_tool_probes_tests_and_links_without_seeing_the_credential(self):
        added = _sources(self.memory, {"action": "add", "type": "http", "url": self.fake.url + "/code",
                                       "auth": {"type": "header", "name": "PRIVATE-TOKEN"}}, Path("."))
        link_id = next(item["id"] for item in sources.links())
        self.assertIn(f"knowitall2 source credential {link_id}", added)
        guide = json.loads(_sources(self.memory, {"action": "discover", "id": link_id}, Path(".")))
        self.assertIn("recipe", guide["guide"])
        self.assertIn("web_address", guide["inventory_fields"])
        with self.assertRaises(MemoryInputError):
            _sources(self.memory, {"action": "probe", "id": link_id, "path": "/api/v4/projects"}, Path("."))
        sources.set_credential(link_id, TOKEN)
        probed = _sources(self.memory, {"action": "probe", "id": link_id, "path": "/api/v4/projects"}, Path("."))
        tested = _sources(self.memory, {"action": "test", "id": link_id, "plan": PROJECTS}, Path("."))
        started = time.monotonic()
        linked = _sources(self.memory, {"action": "link", "id": link_id, "plan": PROJECTS}, Path("."))
        self.assertLess(time.monotonic() - started, 5)   # a tool call never waits for a first poll
        self.assertIn("queued", linked)
        self.assertIsNone(sources.link(link_id)["plan"])
        self.assertIn("waits for its first poll", _sources(self.memory, {"action": "list"}, Path(".")))
        self.assertEqual([link_id], [entry["id"] for entry in sources.due()])
        [report] = sources.poll_due(self.store)
        self.assertIsNone(report.error)
        listed = _sources(self.memory, {"action": "list"}, Path("."))
        self.assertIn("every 60 min", listed)
        self.assertIn("3 records (3 projects)", listed)
        for text in (added, probed, tested, linked, listed):
            self.assertNotIn(TOKEN, text)
        # A queued plan that fails is dropped; the link keeps its plan.
        broken = json.loads(json.dumps(PROJECTS))
        broken["requests"][0]["path"] = "/api/v4/nothing"
        _sources(self.memory, {"action": "link", "id": link_id, "plan": broken}, Path("."))
        [report] = sources.poll_due(self.store)
        self.assertIn("404", report.error)
        self.assertEqual("/api/v4/projects", sources.link(link_id)["plan"]["requests"][0]["path"])
        self.assertIn("was not saved", _sources(self.memory, {"action": "list"}, Path(".")))
        self.assertEqual(3, sum(not row["gone_at"] for row in self.store.observations()))
        self.assertIn("Queued", _sources(self.memory, {"action": "poll", "id": link_id}, Path(".")))
        self.assertEqual([link_id], [entry["id"] for entry in sources.due()])
        sources.poll_due(self.store)
        self.assertEqual([], sources.due())

    def test_a_source_without_sign_in_needs_no_credential(self):
        item = self.add("/backup")
        self.assertNotIn("credential", sources.describe_links().split(":", 2)[-1])
        sources.set_plan(self.store, item["id"], SWITCHES)
        self.assertFalse(sources._secret_path(item["id"]).exists())


class RecipeInventoryTests(AppTestCase):
    def test_the_inventory_shows_networks_projects_and_sites(self):
        fake = FakeServers()
        try:
            store, _ = self.memory()
            try:
                code = sources.add("http", fake.url + "/code", "Code", {"type": "header", "name": "PRIVATE-TOKEN"})
                sources.set_credential(code["id"], TOKEN)
                sources.set_plan(store, code["id"], PROJECTS)
                backups = sources.add("http", fake.url + "/backup", "Backups")
                sources.set_plan(store, backups["id"], SWITCHES)
            finally:
                store.close()
            _, data, _ = self.request("GET", "/api/inventory")
            shelves = {shelf["id"]: shelf["count"] for shelf in data["shelves"]}
            self.assertEqual(3, shelves["projects"])
            self.assertNotIn("networks", shelves)
            self.assertEqual([("site-a", 2), ("site-b", 1)], [(site["name"], site["count"]) for site in data["sites"]])
            rows = {row["name"]: row for row in data["rows"]}
            self.assertEqual("projects", rows["team/app-one"]["shelf"])
            status, page, _ = self.request("GET", f"/api/inventory/{rows['core-sw']['id']}")
            self.assertEqual((200, "site-a", "Config backups"), (status, page["site"], page["source"]))
            self.assertEqual("Interfaces", page["monitored"][0]["tables"][0]["title"])
            _, found, _ = self.request("GET", "/api/inventory?search=printer")
            self.assertIn("core-sw", [row["name"] for row in found["rows"]])
            _, found, _ = self.request("GET", "/api/inventory?search=site-b")
            self.assertEqual(["sw1"], [row["name"] for row in found["rows"]])
        finally:
            fake.close()


if __name__ == "__main__":
    unittest.main()
