"""One row per machine, with nobody sorting records by hand (docs/source-identity-design.md, phase 2).

Every source here is a product the code has never seen, linked by a recipe alone: "Zeta", a hypervisor whose
guests report only a MAC; "Watcher", a monitoring tool that knows names and addresses; and "Leasekeeper", a DHCP
server whose leases are sightings. A guest and the monitored device it is join on Leasekeeper's sighting though
their names differ; a stopped guest joins its device by name; a host joins on its serial; what stays unsure becomes
an agent check, and the agent's answer becomes an assertion every computer reads. The Inventory, each record and
recall show the same machines, and up or down is unknown once its source stops polling.
"""

import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import _support  # noqa: F401  (puts src on the path)
from test_app import AppTestCase
from test_sources import add_system

from knowitall2 import review, sources
from knowitall2.sources import checks, identity, resolve

GUESTS = [
    {"gid": "g1", "label": "cam-guest", "kind": "guest", "nic": "00:16:3e:00:00:07", "state": "running"},
    {"gid": "g2", "label": "db-guest", "kind": "guest", "nic": "00:16:3e:00:00:08", "state": "stopped"},
    {"gid": "g3", "label": "web", "kind": "guest", "nic": "00:16:3e:00:00:09", "state": "running"},
]
HOSTS = [{"hid": "h1", "label": "zeta-host-1", "kind": "metal", "serial": "ZHOST0001"}]
DEVICES = [
    {"dev": "d1", "host": "nvr7.lab.test", "ip": "198.51.100.17", "ok": 1},
    {"dev": "d2", "host": "db-guest.lab.test", "ip": "198.51.100.18", "ok": 0},
    {"dev": "d3", "host": "zeta-host-1.lab.test", "ip": "198.51.100.2", "serial": "ZHOST0001", "ok": 1},
    {"dev": "d5", "host": "web.lab.test", "ip": "198.51.100.40", "ok": 1},
    {"dev": "d6", "host": "web.old.test", "ip": "198.51.100.41", "ok": 1},
]
LEASES = [{"hw": "00:16:3e:00:00:07", "addr": "198.51.100.17", "name": "nvr7"}]

ZETA = {
    "recipe": 1, "label": "Zeta", "interval_minutes": 30,
    "requests": [{"name": "guests", "path": "/guests", "format": "json", "items": "$"},
                 {"name": "hosts", "path": "/hosts", "format": "json", "items": "$"}],
    "records": [
        {"set": "guests", "from": "guests", "kind": "server", "key": "{gid}", "name": "{label}",
         "form": "{kind|map:guest=vm,*=host}", "fields": {"status": "{state|map:running=Up,stopped=Down}"},
         "identifiers": {"mac": ["{nic|mac}"]}},
        {"set": "hosts", "from": "hosts", "kind": "server", "key": "{hid}", "name": "{label}", "form": "host",
         "fields": {"serial": "{serial}"}, "identifiers": {"serial": ["{serial}"]}},
    ],
}
WATCHER = {
    "recipe": 1, "label": "Watcher", "interval_minutes": 30,
    "requests": [{"name": "devices", "path": "/devices", "format": "json", "items": "$"}],
    "records": [{"set": "devices", "from": "devices", "kind": "server", "key": "{dev}", "name": "{host}",
                 "match": {"names": ["{host}"], "addresses": ["{ip}"]},
                 "fields": {"ip": "{ip}", "status": "{ok|map:1=Up,0=Down}"},
                 "identifiers": {"fqdn": ["{host}"], "ip": ["{ip}"], "serial": ["{serial}"]}}],
}
LEASEKEEPER = {
    "recipe": 1, "label": "Leasekeeper", "interval_minutes": 30,
    "requests": [{"name": "servers", "path": "/servers", "format": "json", "items": "$"},
                 {"name": "leases", "for_each": "servers", "path": "/servers/{sid}/leases", "format": "json",
                  "items": "$"}],
    "records": [{"set": "servers", "from": "servers", "kind": "service", "key": "{sid}", "name": "{name}",
                 "identifiers": {"sightings": [{"from": "leases", "mac": "{hw}", "ip": "{addr}"}]}}],
}


class FakeProducts:
    def __init__(self):
        routes = {"/zeta/guests": lambda: GUESTS, "/zeta/hosts": lambda: HOSTS, "/watch/devices": lambda: DEVICES,
                  "/dhcp/servers": lambda: [{"sid": "s1", "name": "lease-1"}],
                  "/dhcp/servers/s1/leases": lambda: LEASES}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                found = routes.get(urlsplit(self.path).path)
                body = json.dumps(found() if found else {"error": "not found"}).encode("utf-8")
                self.send_response(200 if found else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class MachineTests(AppTestCase):
    def setUp(self):
        super().setUp()
        resolve.forget_cached()
        self.fake = FakeProducts()
        self.addCleanup(self.fake.close)
        self.store, self.agent = self.memory()
        self.links = {}
        for recipe, base in ((ZETA, "/zeta"), (WATCHER, "/watch"), (LEASEKEEPER, "/dhcp")):
            if recipe is LEASEKEEPER:
                time.sleep(1.05)   # its poll strictly after the device began to hold the address
            self.links[recipe["label"]] = self.link(recipe, base)
        # Each source polls again, as it would within its interval, so every poll overlaps the others.
        for link in (self.links["Zeta"], self.links["Watcher"]):
            self.assertIsNone(sources.poll_one(self.store, sources.link(link)).error)

    def tearDown(self):
        self.store.close()
        super().tearDown()

    def link(self, recipe, base):
        item = sources.add("http", self.fake.url + base, recipe["label"], {"type": "none"})
        self.assertIsNone(sources.set_plan(self.store, item["id"], json.loads(json.dumps(recipe))).error)
        sources.set_scope(item["id"], "lab")
        sources.review_identifiers(item["id"], accept=True)
        self.assertIsNone(sources.poll_one(self.store, sources.link(item["id"])).error)
        return item["id"]

    def machine_of(self, found, name):
        return next(entry for entry in found if any(record.startswith(name + " ") for record in entry["records"]))

    def test_records_of_unknown_products_join_from_their_recipes_alone(self):
        found = resolve.resolve(self.store)
        # Different names, joined on a third product's sighting of the guest's MAC at the device's address.
        cam = self.machine_of(found["joins"], "cam-guest")
        self.assertEqual(["cam-guest (Zeta)", "nvr7.lab.test (Watcher)"], cam["records"])
        self.assertIn("MAC 00:16:3e:00:00:07 seen at 198.51.100.17 by Leasekeeper", cam["because"])
        # A host joins on its serial; a stopped guest and its device share only their name: one row, by name.
        self.assertEqual(["zeta-host-1 (Zeta)", "zeta-host-1.lab.test (Watcher)"],
                         self.machine_of(found["joins"], "zeta-host-1")["records"])
        self.assertEqual(["db-guest (Zeta)", "db-guest.lab.test (Watcher)"],
                         self.machine_of(found["matched"], "db-guest")["records"])
        # "web" fits two of Watcher's devices: kept apart, and left for agents to check.
        self.assertTrue(any("web (Zeta)" in entry["records"] for entry in found["conflicts"]))
        # The form each recipe declared was kept with the record.
        forms = {row["name"]: row["data"].get("form") for row in self.store.observations()}
        self.assertEqual(("vm", "host"), (forms["cam-guest"], forms["zeta-host-1"]))

    def test_without_the_sighting_the_guest_and_device_stay_two_machines(self):
        LEASES.clear()
        try:
            sources.poll_one(self.store, sources.link(self.links["Leasekeeper"]))
            found = resolve.resolve(self.store)
            self.assertFalse([entry for entry in found["joins"] + found["matched"]
                              if "cam-guest (Zeta)" in entry["records"]])
        finally:
            LEASES.append({"hw": "00:16:3e:00:00:07", "addr": "198.51.100.17", "name": "nvr7"})

    def test_the_inventory_shows_one_row_per_machine_and_recall_reads_the_same(self):
        system = add_system(self.store, self.agent, "nvr7", [("nvr7 records the cameras.", "about")])
        resolve.forget_cached()
        _, data, _ = self.request("GET", "/api/inventory")
        names = sorted(row["name"] for row in data["rows"])
        # cam-guest + nvr7.lab.test are one row, attached to the known system nvr7; nothing is listed twice.
        self.assertEqual(1, names.count("nvr7"))
        self.assertNotIn("cam-guest", names)
        self.assertNotIn("nvr7.lab.test", names)
        self.assertEqual(1, sum(name in ("db-guest", "db-guest.lab.test") for name in names))
        row = next(row for row in data["rows"] if row["name"] == "nvr7")
        self.assertEqual(["Watcher", "Zeta"], sorted(row["monitored"]))
        self.assertEqual("Up", row["status"])
        _, page, _ = self.request("GET", f"/api/inventory/{system}")
        self.assertEqual("proven", page["identity"]["how"])
        self.assertEqual({"Zeta", "Watcher"}, {item["source"] for item in page["monitored"]})
        # Recall reads the same machine: the guest's own record, whose name never matched nvr7, comes with it.
        self.assertEqual({"cam-guest", "nvr7.lab.test"}, {row["name"] for row in sources.for_system(self.store, system)})
        # A record's own id opens its machine's page.
        cam = next(row for row in self.store.observations() if row["name"] == "cam-guest")
        _, same, _ = self.request("GET", f"/api/inventory/{cam['id']}")
        self.assertEqual(system, same["id"])

    def test_an_agent_answers_a_check_and_every_view_follows(self):
        counts = checks.keep_up(self.agent)
        # web against each of Watcher's two web devices first, then the row matched only by name, to verify.
        self.assertEqual(3, counts["machine checks asked"])
        verify = [task for task in self.store.tasks(kind=checks.KIND) if "without proof" in task["prompt"]]
        self.assertEqual(1, len(verify))
        self.assertIn("db-guest", verify[0]["prompt"])
        offered = review.offer_tasks(self.store, project_id=None, now=self.agent.now())
        self.assertEqual(1, len(offered))
        self.assertIn("call settle", offered[0]["prompt"])
        retired = next(row["id"] for row in identity.bindings(self.store) if row["native_key"] == "d6")
        old = next(task for task in self.store.tasks(kind=checks.KIND) if retired in task["facet"])
        answer = review.settle_task(self.agent, old["id"], choice="different_machines",
                                    found="web answers with MAC 00:16:3e:00:00:09; web.old.test is a retired box",
                                    certain=True)
        self.assertIn("Recorded: two machines", answer)
        found = resolve.resolve(self.store)
        self.assertEqual(["web (Zeta)", "web.lab.test (Watcher)"], self.machine_of(found["matched"], "web")["records"])
        # The other check is no longer needed and is closed; the new row matched by name is asked to verify; nothing
        # is asked twice with the same evidence.
        counts = checks.keep_up(self.agent)
        self.assertEqual(1, counts["machine checks no longer needed"])
        self.assertEqual(1, counts["machine checks asked"])
        self.assertTrue(all("without proof" in task["prompt"] for task in self.store.tasks(kind=checks.KIND)))
        self.assertEqual(0, checks.keep_up(self.agent)["machine checks asked"])

    def test_an_answer_to_a_check_whose_evidence_changed_is_not_applied(self):
        checks.keep_up(self.agent)
        retired = next(row["id"] for row in identity.bindings(self.store) if row["native_key"] == "d6")
        task = next(task for task in self.store.tasks(kind=checks.KIND) if retired in task["facet"])
        moved = next(device for device in DEVICES if device["dev"] == "d6")
        moved["ip"] = "198.51.100.99"
        try:
            sources.poll_one(self.store, sources.link(self.links["Watcher"]))
            sources.poll_one(self.store, sources.link(self.links["Watcher"]))   # a list changes after two polls
            answer = review.settle_task(self.agent, task["id"], choice="different_machines",
                                        found="web.old.test is a retired box", certain=True)
        finally:
            moved["ip"] = "198.51.100.41"
        self.assertIn("changed since this was asked", answer)
        self.assertEqual([], resolve.assertions(self.store))

    def test_names_in_two_networks_are_not_one_machine(self):
        sources.set_scope(self.links["Watcher"], "office")
        sources.poll_one(self.store, sources.link(self.links["Watcher"]))
        found = resolve.resolve(self.store)
        self.assertNotIn("db-guest (Zeta)", json.dumps(found["matched"] + found["joins"]))
        entry = next(entry for entry in found["suggestions"] if "db-guest (Zeta)" in entry["records"] + entry.get("with", []))
        self.assertTrue(any("network scope" in reason for reason in entry["evidence"]))

    def test_an_old_sighting_proves_nothing(self):
        # The lease server stopped answering: what it last saw may be an address that has passed to another machine.
        with self.store.transaction():
            self.store.connection.execute("UPDATE source_links SET complete_at = '2026-01-01T00:00:00Z' WHERE id = ?",
                                          (self.links["Leasekeeper"],))
        found = resolve.resolve(self.store)
        self.assertNotIn("cam-guest (Zeta)", json.dumps(found["joins"] + found["matched"]))

    def add_record(self, link, key, name, address):
        """One more machine record, written as a poll would (for cases the fake products do not make)."""

        now = self.agent.now()
        observation = f"obs-extra{key}"
        binding = identity.binding_id(link, "extra", key, 1)
        with self.store.transaction():
            self.store.put_observation(observation_id=observation, source="http", origin=link, name=name,
                                       system_id=None, data=json.dumps({"fields": {"ip": address}, "kind": "server"}),
                                       changed_at=now, seen_at=now)
            identity._upsert(self.store, "source_bindings", {
                "id": binding, "link_id": link, "record_set": "extra", "native_key": key, "generation": 1,
                "revision": "", "observation_id": observation, "system_id": None, "decision": None, "reason": "",
                "first_seen_at": now, "inactive_at": None, "updated_at": now})
            for kind, value in (("name", name), ("ip", address)):
                identity._upsert(self.store, "identifiers", {
                    "id": identity.identifier_id(binding, kind, value, ""), "binding_id": binding, "type": kind,
                    "value": value, "carried": "", "part": "", "first_seen_at": now, "suspended_at": None,
                    "gone_at": None, "updated_at": now})
        return binding

    def test_a_known_system_never_joins_records_whose_addresses_disagree(self):
        self.add_record(self.links["Zeta"], "p1", "printer9", "198.51.100.70")
        self.add_record(self.links["Watcher"], "p2", "printer9", "198.51.100.71")
        add_system(self.store, self.agent, "printer9", [("printer9 prints.", "about")])
        found = resolve.resolve(self.store)
        every = json.dumps(found["matched"] + found["attached"] + found["joins"])
        self.assertNotIn("printer9 (Zeta)", every)
        self.assertTrue(any("printer9 (Zeta)" in entry["records"] and "addresses differ" in entry["reason"]
                            for entry in found["conflicts"]))

    def test_a_refusal_holds_against_a_confirmation_of_another_record_of_the_machine(self):
        from knowitall2.sources import assertions

        keys = {row["native_key"]: row["id"] for row in identity.bindings(self.store)}
        system = add_system(self.store, self.agent, "rack-host", [("rack-host is in the rack.", "about")])
        now = self.agent.now()
        assertions.say(self.store, "same_as", keys["h1"], system, by="test", reason="", now=now)
        assertions.say(self.store, "not_same_as", keys["d3"], system, by="test", reason="", now=now)
        found = resolve.resolve(self.store)
        self.assertFalse([entry for entry in found["attached"] if entry["system"] == "rack-host"])
        self.assertFalse(resolve.work(self.store).for_system(system))
        self.assertTrue(any("said not to be" in entry["reason"] for entry in found["conflicts"]))

    def test_an_address_that_changed_hands_between_polls_proves_nothing(self):
        # The device began to hold the address after the lease server's latest poll: that lease may be the
        # address's previous owner's.
        nvr = next(row["id"] for row in identity.bindings(self.store) if row["native_key"] == "d1")
        with self.store.transaction():
            self.store.connection.execute(
                "UPDATE identifiers SET first_seen_at = '2099-01-01T00:00:00Z' WHERE binding_id = ? AND type = 'ip'",
                (nvr,))
        found = resolve.resolve(self.store)
        self.assertNotIn("cam-guest (Zeta)", json.dumps(found["joins"] + found["matched"]))

    def test_an_address_missing_from_a_poll_starts_its_holding_again(self):
        nvr = next(row["id"] for row in identity.bindings(self.store) if row["native_key"] == "d1")

        def held_since():
            return self.store.connection.execute(
                "SELECT first_seen_at FROM identifiers WHERE binding_id = ? AND type = 'ip' AND gone_at IS NULL",
                (nvr,)).fetchone()[0]

        before = held_since()
        device = next(device for device in DEVICES if device["dev"] == "d1")
        address = device.pop("ip")
        try:
            sources.poll_one(self.store, sources.link(self.links["Watcher"]))   # missing once: suspended
        finally:
            device["ip"] = address
        time.sleep(1.1)
        sources.poll_one(self.store, sources.link(self.links["Watcher"]))       # back, after a break
        self.assertGreater(held_since(), before)
        # The lease server's latest poll came before the device held the address again: no join on it yet.
        found = resolve.resolve(self.store)
        self.assertNotIn("cam-guest (Zeta)", json.dumps(found["joins"] + found["matched"]))
        # Its next poll overlaps, and the join is back.
        time.sleep(1.05)
        sources.poll_one(self.store, sources.link(self.links["Leasekeeper"]))
        self.assertIn(["cam-guest (Zeta)", "nvr7.lab.test (Watcher)"],
                      [entry["records"] for entry in resolve.resolve(self.store)["joins"]])

    def test_a_sighting_in_the_same_second_as_the_address_came_back_proves_nothing(self):
        nvr = next(row["id"] for row in identity.bindings(self.store) if row["native_key"] == "d1")
        held = self.store.connection.execute(
            "SELECT first_seen_at FROM identifiers WHERE binding_id = ? AND type = 'ip'", (nvr,)).fetchone()[0]
        with self.store.transaction():
            self.store.connection.execute("UPDATE source_links SET complete_at = ? WHERE id = ?",
                                          (held, self.links["Leasekeeper"]))
        found = resolve.resolve(self.store)
        self.assertNotIn("cam-guest (Zeta)", json.dumps(found["joins"] + found["matched"]))

    def test_a_refusal_in_one_machine_does_not_drop_others_confirmed_as_the_system(self):
        from knowitall2.sources import assertions

        keys = {row["native_key"]: row["id"] for row in identity.bindings(self.store)}
        system = add_system(self.store, self.agent, "rack-host", [("rack-host is in the rack.", "about")])
        now = self.agent.now()
        # The host machine (h1 + d3) is confirmed as rack-host but d3 refuses it; db-guest is confirmed as it.
        assertions.say(self.store, "same_as", keys["h1"], system, by="test", reason="", now=now)
        assertions.say(self.store, "not_same_as", keys["d3"], system, by="test", reason="", now=now)
        assertions.say(self.store, "same_as", keys["g2"], system, by="test", reason="", now=now)
        machine = resolve.work(self.store).for_system(system)
        self.assertIsNotNone(machine)
        self.assertIn("db-guest (Zeta)", machine.records())
        self.assertNotIn("zeta-host-1 (Zeta)", machine.records())

    def test_a_refused_system_joins_nothing_through_it(self):
        from knowitall2.sources import assertions

        keys = {row["native_key"]: row["id"] for row in identity.bindings(self.store)}
        system = add_system(self.store, self.agent, "rack-host", [("rack-host is in the rack.", "about")])
        now = self.agent.now()
        # h1 and d3 are one machine by serial; h1 and d6 are confirmed as rack-host; d3 was said not to be.
        assertions.say(self.store, "same_as", keys["h1"], system, by="test", reason="", now=now)
        assertions.say(self.store, "same_as", keys["d6"], system, by="test", reason="", now=now)
        assertions.say(self.store, "not_same_as", keys["d3"], system, by="test", reason="", now=now)
        found = resolve.resolve(self.store)
        host = self.machine_of(found["joins"], "zeta-host-1")
        self.assertNotIn("web.old.test (Watcher)", host["records"])
        self.assertFalse(resolve.work(self.store).for_system(system) is not None
                         and "zeta-host-1 (Zeta)" in resolve.work(self.store).for_system(system).records())

    def test_an_unsure_answer_to_a_changed_check_closes_it(self):
        checks.keep_up(self.agent)
        retired = next(row["id"] for row in identity.bindings(self.store) if row["native_key"] == "d6")
        task = next(task for task in self.store.tasks(kind=checks.KIND) if retired in task["facet"])
        moved = next(device for device in DEVICES if device["dev"] == "d6")
        moved["ip"] = "198.51.100.98"
        try:
            sources.poll_one(self.store, sources.link(self.links["Watcher"]))
            sources.poll_one(self.store, sources.link(self.links["Watcher"]))
            answer = review.settle_task(self.agent, task["id"], choice="same_machine", found="could not reach it",
                                        certain=False)
        finally:
            moved["ip"] = "198.51.100.41"
        self.assertIn("changed since this was asked", answer)
        self.assertEqual("done", self.store.task(task["id"])["status"])

    def test_a_confirmation_never_reunites_records_said_not_to_be_the_same(self):
        from knowitall2.sources import assertions

        keys = {row["native_key"]: row["id"] for row in identity.bindings(self.store)}
        now = self.agent.now()
        # zeta-host-1 (Zeta, h1) and zeta-host-1.lab.test (Watcher, d3) are one machine by serial.
        assertions.say(self.store, "not_same_as", keys["d6"], keys["h1"], by="test", reason="", now=now)
        assertions.say(self.store, "same_as", keys["d6"], keys["d3"], by="test", reason="", now=now)
        found = resolve.resolve(self.store)
        host = self.machine_of(found["joins"], "zeta-host-1")
        self.assertNotIn("web.old.test (Watcher)", host["records"])
        self.assertTrue(any("said not to be the same" in entry["reason"] for entry in found["conflicts"]))

    def test_an_unsure_answer_changes_nothing(self):
        checks.keep_up(self.agent)
        task = self.store.tasks(kind=checks.KIND)[0]
        answer = review.settle_task(self.agent, task["id"], choice="same_machine", found="could not reach it",
                                    certain=False)
        self.assertIn("stays open", answer)
        self.assertEqual("open", self.store.task(task["id"])["status"])
        self.assertEqual([], resolve.assertions(self.store))

    def test_not_this_machine_splits_a_row_matched_by_name(self):
        db = {row["name"]: row["id"] for row in self.store.observations() if row["name"].startswith("db-guest")}
        resolve.forget_cached()
        _, data, _ = self.request("GET", "/api/inventory")
        row = next(row for row in data["rows"] if row["name"] in ("db-guest", "db-guest.lab.test"))
        _, page, _ = self.request("GET", f"/api/inventory/{row['id']}")
        self.assertEqual("name", page["identity"]["how"])
        # Its confirmation is waiting on an agent; the pair is not offered as "may be the same" (it is one row).
        self.assertTrue(page["identity"]["verifying"])
        members = {record["id"] for record in page["identity"]["records"]}
        self.assertFalse([check for check in page["checks"] if check["second"] in members])
        member =next(record for record in page["identity"]["records"] if record["observation"] == db["db-guest"])
        status, said, _ = self.request("POST", "/api/inventory/assert", body={
            "action": "apart_all", "first": member["id"], "others": member["others"]})
        self.assertEqual((200, "Recorded as a separate machine."), (status, said["message"]))
        _, data, _ = self.request("GET", "/api/inventory")
        names = [row["name"] for row in data["rows"]]
        self.assertIn("db-guest", names)
        self.assertIn("db-guest.lab.test", names)
        # And never offered back as a suggestion.
        found = resolve.resolve(self.store)
        self.assertNotIn("db-guest (Zeta)", json.dumps(found["suggestions"] + found["matched"]))

    def test_up_or_down_is_unknown_once_its_source_stops_polling(self):
        watcher = self.links["Watcher"]
        with self.store.transaction():
            self.store.connection.execute("UPDATE source_links SET complete_at = '2026-01-01T00:00:00Z', "
                                          "updated_at = '2026-01-01T00:00:00Z' WHERE id = ?", (watcher,))
        resolve.forget_cached()
        _, data, _ = self.request("GET", "/api/inventory")
        web = next(row for row in data["rows"] if row["name"] == "web.lab.test")
        self.assertEqual(("Unknown", "2026-01-01T00:00:00Z"), (web["status"], web["status_stale_since"]))
        # A machine another, fresh source also reports keeps that source's state.
        cam = next(row for row in data["rows"] if row["name"] == "cam-guest")
        self.assertEqual("Up", cam["status"])

    def test_resolving_thousands_of_records_is_a_lookup_per_value(self):
        now = "2026-12-15T12:00:00Z"
        count = 2500
        with self.store.transaction():
            for link, prefix in ((self.links["Zeta"], "z"), (self.links["Watcher"], "w")):
                for number in range(count):
                    observation = f"obs-scale{prefix}{number:07d}"
                    self.store.put_observation(observation_id=observation, source="http", origin=link,
                                               name=f"host{number}", system_id=None,
                                               data=json.dumps({"fields": {}, "kind": "server"}), changed_at=now,
                                               seen_at=now)
                    binding = identity.binding_id(link, "scale", str(number), 1)
                    identity._upsert(self.store, "source_bindings", {
                        "id": binding, "link_id": link, "record_set": "scale", "native_key": str(number),
                        "generation": 1, "revision": "", "observation_id": observation, "system_id": None,
                        "decision": None, "reason": "", "first_seen_at": now, "inactive_at": None,
                        "updated_at": now})
                    for kind, value in (("name", f"host{number}"), ("mac", f"00:16:3e:{number // 65536:02x}:"
                                                                          f"{number // 256 % 256:02x}:{number % 256:02x}")):
                        identity._upsert(self.store, "identifiers", {
                            "id": identity.identifier_id(binding, kind, value, ""), "binding_id": binding,
                            "type": kind, "value": value, "carried": "", "part": "", "first_seen_at": now,
                            "suspended_at": None, "gone_at": None, "updated_at": now})
        started = time.monotonic()
        found = resolve.resolve(self.store)
        self.assertLess(time.monotonic() - started, 30)
        self.assertGreaterEqual(found["counts"]["matched"], count)


class DeclaredEvidenceTests(unittest.TestCase):
    def test_a_declared_form_is_one_of_the_known_forms_and_groups_physical_machines(self):
        from knowitall2.sources import evidence

        self.assertEqual(("vm", "host", "management", "appliance", "network", ""),
                         (evidence.form("Virtual Machine"), evidence.form("bare-metal"), evidence.form("iDRAC"),
                          evidence.form("NAS"), evidence.form("switch"), evidence.form("toaster")))
        self.assertTrue(evidence.compatible_forms("appliance", "host"))   # a NAS one source calls a server
        self.assertFalse(evidence.compatible_forms("vm", "host"))
        self.assertFalse(evidence.compatible_forms("management", ""))
        self.assertTrue(evidence.compatible_forms("", "vm"))

    def test_a_sighting_needs_an_address_and_a_recipe_checks_where_it_comes_from(self):
        from knowitall2.sources import evidence, recipe

        self.assertIsNone(evidence.item("sighting", "00:16:3e:00:00:07"))
        self.assertEqual({"type": "sighting", "value": "00:16:3e:00:00:07", "with": "198.51.100.17"},
                         evidence.item("sighting", "00-16-3E-00-00-07", carried="198.51.100.17"))
        bad = json.loads(json.dumps(LEASEKEEPER))
        bad["records"][0]["identifiers"]["sightings"][0]["from"] = "servers"
        with self.assertRaises(sources.SourceError):
            recipe.check(bad)
        checked = recipe.check(json.loads(json.dumps(LEASEKEEPER)))
        self.assertEqual([{"from": "leases", "mac": "hw", "ip": "addr"}],
                         checked["records"][0]["identifiers"]["sightings"])
        # A checked recipe read back (a link exported from another computer) checks the same.
        self.assertEqual(checked, recipe.check(checked))


if __name__ == "__main__":
    unittest.main()
