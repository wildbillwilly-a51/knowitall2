"""The Inventory: asset records filled from memories, and the list, search and record pages built on them."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_app import AppTestCase

from knowitall2 import catalog, sync
from knowitall2.learning import assets
from knowitall2.learning.extractor import ExtractionError
from knowitall2.memory import Memory
from knowitall2.paths import database_path
from knowitall2.store import SCHEMA_VERSION, SYNCED_TABLES, Store

NOW = "2026-12-12T12:00:00Z"


def add_system(store: Store, memory: Memory, name: str, texts: list[tuple[str, str]], *, kind: str = "server",
               aliases: list[str] | None = None) -> tuple[str, list[str]]:
    system_id = catalog.system_id_for(name)
    store.upsert_system(system_id=system_id, name=name, kind=kind, aliases=aliases or [],
                        area="Servers and virtual machines", now=NOW)
    ids = []
    for text, facet in texts:
        row = memory.remember(text, source="observed").record
        store.set_note(row.id, headline=text, system_id=system_id, facet=facet, written_by="catalog", now=NOW)
        ids.append(row.id)
    return system_id, ids


def empty_fields() -> dict:
    return {key: {"value": "", "as_of": "", "older": "", "cite": []} for key in assets.FIELDS}


class FakeEngine:
    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.calls = answer, error, []

    def run(self, text, *, schema, system_prompt):
        self.calls.append(text)
        if self.error is not None:
            raise self.error
        return self.answer(text) if callable(self.answer) else self.answer


class AssetFillingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(Path(self.temporary.name) / "home")})
        self.environment.start()
        self.store = Store.open(database_path())
        self.memory = Memory(self.store, agent="codex")
        self.host, self.ids = add_system(self.store, self.memory, "vault-node", [
            ("vault-node is an Ubuntu 24.04 server at 192.0.2.42.", "about"),
            ("Agents reach vault-node with ssh admin@192.0.2.42.", "access"),
            ("As of 2026-12-07, vault-node has 32 GiB RAM (was 16 GiB).", "status"),
        ])

    def tearDown(self) -> None:
        self.store.close()
        self.environment.stop()
        self.temporary.cleanup()

    def answer(self, *_):
        about, access, status = self.ids
        fields = empty_fields()
        fields["ip"] = {"value": "192.0.2.42", "as_of": "2026-12-01", "older": "", "cite": [f"[{about}]"]}
        fields["os"] = {"value": "Ubuntu 24.04", "as_of": "not a date", "older": "", "cite": [about, "k-0000000000"]}
        fields["memory"] = {"value": "32 GiB", "as_of": "2026-12-07", "older": "16 GiB", "cite": [status]}
        fields["model"] = {"value": "Invented", "as_of": "", "older": "", "cite": ["k-0000000000"]}
        fields["signin"] = {"value": "password=hunter22", "as_of": "", "older": "", "cite": [access]}
        return {
            "summary": "Ubuntu server for the vault",
            "fields": fields,
            "software": [{"name": "Vault", "version": "1.2", "port": "8200", "notes": "", "cite": [about]},
                         {"name": "Made up", "version": "", "port": "", "notes": "", "cite": []}],
            "access": [{"method": "SSH", "detail": "ssh admin@192.0.2.42", "notes": "admin key", "cite": [access]}],
            "changes": [{"date": "2026-11-01", "text": "Built", "cite": [about]},
                        {"date": "2026-12-07", "text": "Memory raised to 32 GiB", "cite": [status]}],
            "notes": [{"text": "Use the IP, not the name.", "cite": [access]}],
        }

    def test_a_record_keeps_only_values_that_cite_a_memory_it_was_shown(self) -> None:
        engine = FakeEngine(self.answer)
        report = assets.fill_records(self.store, engine, budget=3)
        self.assertEqual((1, 1, 0), (report.calls, report.filled, report.deferred))
        record = self.store.system(self.host)["asset"]
        about, access, status = self.ids
        self.assertEqual({"ip", "os", "memory", "signin"}, set(record["fields"]))
        self.assertEqual(([about], "2026-12-01"), (record["fields"]["ip"]["cite"], record["fields"]["ip"]["as_of"]))
        self.assertEqual(("", [about]), (record["fields"]["os"]["as_of"], record["fields"]["os"]["cite"]))
        self.assertEqual("16 GiB", record["fields"]["memory"]["older"])
        self.assertNotIn("hunter22", record["fields"]["signin"]["value"])
        self.assertEqual(["Vault"], [row["name"] for row in record["software"]])
        self.assertEqual(["2026-12-07", "2026-11-01"], [row["date"] for row in record["changes"]])
        self.assertEqual(3, record["memories"])
        # Filled for these memories: not due again until they change.
        self.assertEqual([], assets.due(self.store))
        self.assertIn(status, engine.calls[0])
        assets.fill_records(self.store, engine, budget=3)
        self.assertEqual(1, len(engine.calls))
        add_system(self.store, self.memory, "vault-node", [("vault-node now runs Ubuntu 26.04.", "status")])
        self.assertEqual([self.host], [item[0]["id"] for item in assets.due(self.store)])

    def test_a_value_cannot_point_where_no_memory_it_cites_points(self) -> None:
        def answer(*_):
            found = self.answer()
            about, access, _ = self.ids
            found["fields"]["web_address"] = {"value": "https://evil.example.org/login", "as_of": "", "older": "",
                                              "cite": [about]}
            found["fields"]["admin_url"] = {"value": "https://192.0.2.42:8200/ui", "as_of": "", "older": "",
                                            "cite": [about]}
            found["access"] += [{"method": "SSH", "detail": "ssh root@203.0.113.9", "notes": "", "cite": [access]},
                                {"method": "SSH", "detail": "ssh admin@192.0.2.4", "notes": "", "cite": [access]},
                                {"method": "SSH", "detail": "ssh root@192.0.2.42", "notes": "", "cite": [access]},
                                {"method": "SSH", "detail": "ssh admin@otherbox", "notes": "", "cite": [access]}]
            return found

        assets.fill_records(self.store, FakeEngine(answer), budget=1)
        record = self.store.system(self.host)["asset"]
        self.assertNotIn("web_address", record["fields"])   # a host no memory names
        self.assertNotIn("admin_url", record["fields"])     # a URL no memory gives word for word
        self.assertEqual(["ssh admin@192.0.2.42"], [row["detail"] for row in record["access"]])
        said = {"k-1": "Reach it with ssh admin@edgebox-prod or at https://console.example.org:8443/ today.",
                "k-2": "The console is https://console.example.org:8443. Agents use `ssh admin@edgebox`."}
        for value, memory, expected in (("ssh admin@edgebox", "k-1", False), ("ssh admin@edgebox", "k-2", True),
                                        ("https://console.example.org:844", "k-1", False),
                                        ("https://console.example.org:8443", "k-1", True),
                                        ("https://console.example.org:8443/", "k-2", True)):
            with self.subTest(value=value, memory=memory):
                self.assertEqual(expected, assets._direct(value, [memory], said, value.startswith("ssh")))
        self.assertEqual(["example.org", "203.0.113.9", "/srv/vault", "aa-bb-cc-dd-ee-12", "host.example.net"],
                         assets.pointers("see www.example.org, ssh me@203.0.113.9 /srv/vault aa-bb-cc-dd-ee-12 e.g. "
                                         "host.example.net:8443"))

    def test_an_answer_that_is_not_whole_never_replaces_a_record(self) -> None:
        for broken in ("no notes", "summary not text", "a field missing", "an empty field", "a row without its cite",
                       "a row's member not text"):
            def partial(*_):
                found = self.answer()
                if broken == "no notes":
                    del found["notes"]
                elif broken == "summary not text":
                    found["summary"] = ["a list"]
                elif broken == "a field missing":
                    del found["fields"]["serial"]
                elif broken == "an empty field":
                    found["fields"]["serial"] = {}
                elif broken == "a row without its cite":
                    del found["software"][0]["cite"]
                else:
                    found["access"][0]["detail"] = ["ssh", "x"]
                return found

            with self.subTest(broken=broken):
                report = assets.fill_records(self.store, FakeEngine(partial), budget=1)
                self.assertEqual(0, report.filled)
                self.assertIsNone(self.store.system(self.host)["asset"])
        # Nor a record already filled.
        self.store.connection.execute("DELETE FROM meta WHERE key = ?", (assets.SKIPS_KEY,))
        self.store.connection.commit()
        assets.fill_records(self.store, FakeEngine(self.answer), budget=1)
        filled = self.store.system(self.host)["asset"]
        add_system(self.store, self.memory, "vault-node", [("vault-node now runs Ubuntu 26.04.", "status")])
        report = assets.fill_records(self.store, FakeEngine(lambda *_: {**self.answer(), "fields": {
            **{key: {} for key in assets.FIELDS}, "ip": self.answer()["fields"]["ip"]}}), budget=1)
        self.assertEqual(0, report.filled)
        self.assertEqual(filled, self.store.system(self.host)["asset"])

    def test_projects_and_systems_with_one_memory_are_not_filled(self) -> None:
        add_system(self.store, self.memory, "tiny", [("tiny is a test box.", "about")])
        add_system(self.store, self.memory, "Board project", [("Board project is a web app.", "about"),
                                                              ("Board project uses Python.", "about")], kind="project")
        self.assertEqual([self.host], [item[0]["id"] for item in assets.due(self.store)])
        engine = FakeEngine(self.answer)
        report = assets.fill_records(self.store, engine, budget=0)
        self.assertEqual((0, 1), (report.calls, report.deferred))
        self.assertEqual([], engine.calls)

    def test_failing_twice_for_the_same_memories_keeps_the_record_as_it_is(self) -> None:
        engine = FakeEngine(error=ExtractionError("the answer did not parse"))
        first = assets.fill_records(self.store, engine, budget=1)
        self.assertEqual((1, 1, 0), (first.calls, first.failed, first.kept))
        self.assertEqual([self.host], [item[0]["id"] for item in assets.due(self.store)])
        second = assets.fill_records(self.store, engine, budget=1)
        self.assertEqual((1, 0, 1), (second.calls, second.failed, second.kept))
        self.assertEqual([], assets.due(self.store))
        self.assertIsNone(self.store.system(self.host)["asset"])

    def test_an_empty_answer_counts_as_a_failure(self) -> None:
        report = assets.fill_records(self.store, FakeEngine({"summary": "x", "fields": empty_fields(), "software": [],
                                                             "access": [], "changes": [], "notes": []}), budget=1)
        self.assertEqual((1, 0, 1), (report.calls, report.filled, report.failed))

    def test_a_blocking_engine_stops_the_run(self) -> None:
        report = assets.fill_records(self.store, FakeEngine(error=ExtractionError("signed out", blocking=True)), budget=2)
        self.assertEqual(("signed out", 0), (report.blocked, report.calls))
        self.assertEqual([self.host], [item[0]["id"] for item in assets.due(self.store)])

    def test_the_newest_memories_are_always_shown(self) -> None:
        records = [{"id": f"k-{index:010d}", "created_at": f"2026-{1 + index // 28:02d}-{1 + index % 28:02d}T00:00:00Z",
                    "confirmed_at": None, "recall_count": 0 if index >= 100 else 5, "verification": "observed"}
                   for index in range(120)]
        chosen = {item["id"] for item in assets._chosen(records)}
        self.assertEqual(assets.OWN_MEMORIES, len(chosen))
        self.assertTrue({record["id"] for record in records[-assets.NEWEST_MEMORIES:]} <= chosen)

    def test_the_asset_columns_sync(self) -> None:
        self.assertEqual(str(SCHEMA_VERSION), self.store.get_meta("schema_version"))
        table = SYNCED_TABLES["systems"]
        self.assertIn("asset", table.columns)
        self.assertIn("asset", table.prose)
        row = sync.check_row(table, self.host, {"id": self.host, "asset": json.dumps({"format": 1}), "asset_from": None})
        self.assertIsNone(row["asset_from"])


class InventoryPageTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        store, memory = self.memory()
        try:
            self.host, self.ids = add_system(store, memory, "vault-node", [
                ("vault-node is an Ubuntu 24.04 server at 192.0.2.42.", "about"),
                ("Agents reach vault-node with ssh admin@192.0.2.42.", "access"),
                ("vault-node's disk filled up on 2026-11-23.", "lesson"),
            ], aliases=["vault.example.net", "192.0.2.42"])
            self.forge, _ = add_system(store, memory, "Forge service", [
                ("Forge service keeps the source code.", "about"),
                ("Forge service runs on vault-node.", "where"),
            ], kind="service", aliases=["192.0.2.77"])
            about, access, lesson = self.ids
            fields = {
                "type": {"value": "Virtual machine", "as_of": "", "older": "", "cite": [about]},
                "ip": {"value": "192.0.2.42", "as_of": "2026-12-01", "older": "", "cite": [about]},
                "os": {"value": "Ubuntu 24.04", "as_of": "", "older": "Ubuntu 22.04", "cite": [about]},
                "serial": {"value": "SN-4242", "as_of": "", "older": "", "cite": [about]},
            }
            record = {"format": 1, "summary": "Ubuntu VM that holds the vault", "fields": fields,
                      "software": [{"name": "Forge service", "version": "17", "port": "443", "notes": "web",
                                    "cite": [about]}],
                      "access": [{"method": "SSH", "detail": "ssh admin@192.0.2.42", "notes": "", "cite": [access, about]},
                                 {"method": "SSH", "detail": "ssh admin@192.0.2.4", "notes": "", "cite": [access]}],
                      "changes": [{"date": "2026-11-23", "text": "Disk cleaned", "cite": [lesson]}],
                      "notes": [{"text": "Use the IP.", "cite": [access]}], "filled_at": NOW, "memories": 3}
            store.set_system_asset(self.host, asset=json.dumps(record), asset_from="i1:x", now=NOW)
            forge = {"format": 1, "summary": "Source code service",
                     "fields": {"runs_on": {"value": "vault-node (VM)", "as_of": "", "older": "", "cite": [about]}},
                     "software": [], "access": [], "changes": [], "notes": [], "filled_at": NOW, "memories": 2}
            store.set_system_asset(self.forge, asset=json.dumps(forge), asset_from="i1:y", now=NOW)
            self.project, _ = add_system(store, memory, "Board project", [("Board project is a web app.", "about")],
                                         kind="project")
        finally:
            store.close()

    def test_the_list_has_one_row_for_each_asset_and_project(self) -> None:
        status, data, _ = self.request("GET", "/api/inventory")
        self.assertEqual(200, status)
        self.assertEqual(["Board project", "Forge service", "vault-node"], [row["name"] for row in data["rows"]])
        self.assertEqual(("Project", "projects", False), (data["rows"][0]["type"], data["rows"][0]["shelf"],
                                                          data["rows"][0]["filled"]))
        host = data["rows"][2]
        self.assertEqual(("Virtual machine", "192.0.2.42", "Ubuntu 24.04", "servers"),
                         (host["type"], host["ip"], host["os"], host["shelf"]))
        self.assertEqual("vault-node (VM)", data["rows"][1]["runs_on"])
        self.assertEqual({"servers": 1, "services": 1, "devices": 0, "software": 0, "projects": 1},
                         {shelf["id"]: shelf["count"] for shelf in data["shelves"]})

    def test_search_finds_an_asset_by_any_field_and_says_what_matched(self) -> None:
        _, found, _ = self.request("GET", "/api/inventory?search=SN-4242")
        self.assertEqual([("vault-node", "Serial or service tag")],
                         [(row["name"], row["matched"]["label"]) for row in found["rows"]])
        _, by_name, _ = self.request("GET", "/api/inventory?search=vault.example.net")
        self.assertEqual(["vault-node"], [row["name"] for row in by_name["rows"]])
        self.assertIsNone(by_name["rows"][0]["matched"])
        _, by_ip, _ = self.request("GET", "/api/inventory?search=192.0.2.42")
        self.assertEqual("vault-node", by_ip["rows"][0]["name"])
        _, nothing, _ = self.request("GET", "/api/inventory?search=zebra")
        self.assertEqual([], nothing["rows"])

    def test_a_record_shows_panels_tables_sources_and_what_runs_on_it(self) -> None:
        status, page, _ = self.request("GET", f"/api/inventory/{self.host}")
        self.assertEqual(200, status)
        about, access, lesson = self.ids
        self.assertTrue(page["filled"])
        self.assertEqual(["Identity", "Network", "System", "Hardware"], [panel["title"] for panel in page["panels"]])
        os_row = page["panels"][2]["rows"][0]
        self.assertEqual(("Operating system", "Ubuntu 24.04", "Ubuntu 22.04", [1]),
                         (os_row["label"], os_row["value"], os_row["older"], os_row["sources"]))
        self.assertEqual(("web", [1]), (page["software"][0]["notes"], page["software"][0]["sources"]))
        self.assertEqual([2, 1], page["access"][0]["sources"])
        # Only what a cited memory gives whole: not a shorter address that is part of a longer one.
        self.assertEqual(["ssh admin@192.0.2.42"], [row["detail"] for row in page["access"]])
        self.assertEqual(["Use the IP."], [row["text"] for row in page["facts"]])
        self.assertEqual([(1, about), (2, access), (3, lesson)], [(note["n"], note["id"]) for note in page["sources"]])
        self.assertEqual([self.forge], [item["id"] for item in page["hosts"]])
        self.assertEqual([self.forge], [link["id"] for link in page["links"]])
        _, forge, _ = self.request("GET", f"/api/inventory/{self.forge}")
        self.assertEqual([self.host], [item["id"] for item in forge["installed_on"]])

    def test_a_value_whose_memories_were_all_retired_is_not_shown(self) -> None:
        about, access, lesson = self.ids
        store, _ = self.memory()
        try:
            store.connection.execute("UPDATE records SET status = 'retired' WHERE id IN (?, ?)", (access, lesson))
            store.connection.commit()
        finally:
            store.close()
        _, page, _ = self.request("GET", f"/api/inventory/{self.host}")
        # It also cites the about memory, which names the host but does not give the command: not offered.
        self.assertEqual([], page["access"])
        self.assertEqual([], page["facts"])     # cited only the retired access memory
        self.assertEqual([], page["changes"])
        self.assertEqual("Ubuntu 24.04", page["panels"][2]["rows"][0]["value"])
        _, found, _ = self.request("GET", "/api/inventory?search=Disk%20cleaned")
        self.assertEqual([], found["rows"])

    def test_an_unfilled_record_shows_what_its_names_tell(self) -> None:
        store, _ = self.memory()
        try:
            store.set_system_asset(self.forge, asset="", asset_from="i1:y", now=NOW)
        finally:
            store.close()
        status, page, _ = self.request("GET", f"/api/inventory/{self.forge}")
        self.assertEqual(200, status)
        self.assertFalse(page["filled"])
        self.assertEqual([("IP address", "192.0.2.77")],
                         [(row["label"], row["value"]) for panel in page["panels"] for row in panel["rows"]])

    def test_an_unknown_record_is_not_found(self) -> None:
        status, _, _ = self.request("GET", "/api/inventory/sys-000000000000")
        self.assertEqual(404, status)


PROJECT_NOW = "2026-12-14T12:00:00Z"


def project_answer(ids: list[str]):
    about, decision, howto = ids[:3]

    def answer(*_):
        fields = {key: {"value": "", "as_of": "", "older": "", "cite": []} for key in assets.PROJECT_FIELDS}
        fields["purpose"] = {"value": "Task boards for the team", "as_of": "2026-12-01", "older": "", "cite": [about]}
        fields["version"] = {"value": "Revision 3f4bbc4", "as_of": "2026-12-10", "older": "Revision 1a2b3c4",
                             "cite": [howto]}
        fields["database"] = {"value": "Invented", "as_of": "", "older": "", "cite": ["k-0000000000"]}
        fields["signin"] = {"value": "password=hunter22", "as_of": "", "older": "", "cite": [about]}
        return {
            "summary": "Task board web app",
            "fields": fields,
            "now": [{"date": "2026-12-01", "what": "Older work", "cite": [about]},
                    {"date": "2026-12-12", "what": "Mobile subtasks", "cite": [howto]},
                    {"date": "", "what": "Undated but cited", "cite": [about]},
                    {"date": "2026-12-13", "what": "Uncited", "cite": []}],
            "decisions": [{"date": "2026-12-11", "decision": "Use the ELD schedule", "why": "The owner chose it",
                           "cite": [decision]},
                          {"date": "2026-12-11", "decision": "", "why": "no decision", "cite": [decision]}],
            "rules": [], "systems": [{"system": "Saltbox", "used_for": "Production host", "cite": [howto]}],
            "howto": [{"task": "Deploy", "how": "Run release.py on Saltbox with token=abc123secret456def", "cite": [howto]},
                      {"task": "Check", "how": "`python release.py --check`", "cite": [howto]}],
            "gotchas": [],
        }
    return answer


class ProjectRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(Path(self.temporary.name) / "home")})
        self.environment.start()
        self.store = Store.open(database_path())
        self.memory = Memory(self.store, agent="codex")
        self.host, _ = add_system(self.store, self.memory, "vault-node", [
            ("vault-node is an Ubuntu 24.04 server.", "about"), ("Agents reach vault-node with ssh.", "access")])
        self.project, self.ids = add_system(self.store, self.memory, "Board project", [
            ("Board project is a task board web app for the team.", "about"),
            ("The owner decided Board project uses the ELD schedule as its outage template.", "decision"),
            ("Board project deploys to Saltbox with release.py; revision 3f4bbc4 is live.", "howto"),
        ], kind="project")

    def tearDown(self) -> None:
        self.store.close()
        self.environment.stop()
        self.temporary.cleanup()

    def fill(self, engine, **options):
        return assets.fill_records(self.store, engine, budget=3, profiles=("project",),
                                   clock=lambda: PROJECT_NOW, **options)

    def test_projects_have_their_own_calls_and_only_cited_facts_are_kept(self) -> None:
        self.assertEqual([self.host], [item[0]["id"] for item in assets.due(self.store)])
        self.assertEqual([self.project], [item[0]["id"] for item in assets.due(self.store, profiles=("project",))])
        engine = FakeEngine(project_answer(self.ids))
        report = self.fill(engine)
        self.assertEqual((1, 1), (report.calls, report.filled))
        self.assertTrue(report.describe().startswith("Project records:"))
        self.assertIn("Project: Board project", engine.calls[0])
        self.assertIsNone(self.store.system(self.host)["asset"])
        record = self.store.system(self.project)["asset"]
        self.assertEqual(("project", "Task board web app"), (record["profile"], record["summary"]))
        self.assertEqual({"purpose", "version", "signin"}, set(record["fields"]))
        self.assertEqual("Revision 1a2b3c4", record["fields"]["version"]["older"])
        self.assertNotIn("hunter22", record["fields"]["signin"]["value"])
        # An undated row is kept when cited; an uncited one is not; newest first.
        self.assertEqual(["Mobile subtasks", "Older work", "Undated but cited"], [row["what"] for row in record["now"]])
        self.assertEqual(["Use the ELD schedule"], [row["decision"] for row in record["decisions"]])
        self.assertNotIn("abc123secret456def", record["howto"][0]["how"])
        self.assertEqual([], assets.due(self.store, profiles=("project",)))

    def test_a_busy_project_is_refilled_at_most_every_few_days(self) -> None:
        self.fill(FakeEngine(project_answer(self.ids)))
        add_system(self.store, self.memory, "Board project", [("Board project now has folios.", "about")],
                   kind="project")
        soon = assets.due(self.store, profiles=("project",), now=catalog._parse(PROJECT_NOW))
        self.assertEqual([], soon)
        later = catalog._parse("2026-12-18T12:00:00Z")
        self.assertEqual([self.project], [item[0]["id"] for item in
                                          assets.due(self.store, profiles=("project",), now=later)])

    def test_a_confirmed_memory_changes_a_project_fingerprint(self) -> None:
        records = self.store.system_records(self.project)
        before = assets.fingerprint(records, [], "project")
        records[0] = {**records[0], "verification": "user_stated"}
        self.assertNotEqual(before, assets.fingerprint(records, [], "project"))
        self.assertTrue(before.startswith("p1:"))

    def test_a_project_re_filed_as_software_hides_its_record_and_is_due_as_an_asset(self) -> None:
        self.fill(FakeEngine(project_answer(self.ids)))
        system = self.store.system(self.project)
        self.store.upsert_system(system_id=self.project, name=system["name"], area=system["area"], kind="software",
                                 aliases=[], now=PROJECT_NOW)
        moved = self.store.system(self.project)
        self.assertFalse(assets.matches(moved))
        self.assertIn(self.project, [item[0]["id"] for item in assets.due(self.store)])
        self.assertEqual([], assets.due(self.store, profiles=("project",)))

    def test_a_kind_changed_during_the_call_is_not_stored(self) -> None:
        answer = project_answer(self.ids)

        def moving(text):
            system = self.store.system(self.project)
            self.store.upsert_system(system_id=self.project, name=system["name"], area=system["area"],
                                     kind="practice", aliases=[], now=PROJECT_NOW)
            return answer(text)

        report = self.fill(FakeEngine(moving))
        self.assertEqual((1, 0), (report.calls, report.filled))
        self.assertIsNone(self.store.system(self.project)["asset"])

    def test_nothing_is_called_or_stored_without_the_upkeep_turn(self) -> None:
        engine = FakeEngine(project_answer(self.ids))
        report = self.fill(engine, still_ours=lambda: False)
        self.assertEqual((0, 0), (report.calls, report.filled))
        self.assertIn("turn", report.blocked)
        self.assertEqual([], engine.calls)
        answers = iter([True, False])
        report = self.fill(engine, still_ours=lambda: next(answers))
        self.assertEqual((1, 0), (report.calls, report.filled))
        self.assertIsNone(self.store.system(self.project)["asset"])

    def test_asset_name_is_not_hostname_evidence(self):
        self.assertFalse(assets._hostname_stated("Finch", ["a"], {"a": "Finch is a physical server."}))
        self.assertTrue(assets._hostname_stated("Finch", ["a"], {"a": "Its hostname is Finch."}))
        self.assertFalse(assets._hostname_stated("Finch", ["a"], {"a": "Hostname: Finch-Test"}))

    def test_demo_is_not_the_main_address(self):
        url = "https://example.test/app"
        self.assertFalse(assets._main_url(url, ["a"], {"a": f"Only the demo runs at {url}."}))
        self.assertTrue(assets._main_url(url, ["a"], {"a": f"The main site runs at {url}."}))
        ids = list("abcde")
        self.assertEqual([], assets._cites(ids, set(ids)))

    def test_a_project_value_may_only_point_where_its_memories_do(self) -> None:
        about, decision, howto = self.ids
        texts = {item["id"]: item["text"] for item in self.store.system_records(self.project)}
        answer = project_answer(self.ids)()
        answer["fields"]["runs_on"] = {"value": "otherhost.example.net", "as_of": "", "older": "", "cite": [howto]}
        answer["fields"]["web_address"] = {"value": "https://board.example.net/", "as_of": "", "older": "",
                                           "cite": [about]}
        answer["howto"].append({"task": "Open it", "how": "Browse https://board.example.net", "cite": [howto]})
        record = assets.clean(answer, set(texts), texts, "Board project", "project")
        self.assertNotIn("runs_on", record["fields"])
        self.assertNotIn("web_address", record["fields"])
        self.assertEqual(["Deploy"], [row["task"] for row in record["howto"]])
        self.assertIn("version", record["fields"])

    def test_a_copy_button_gets_only_a_command_a_memory_gives_word_for_word(self) -> None:
        texts = {"k-1": "Reach it with `ssh -o BatchMode=yes admin@192.0.2.12` from the workstation.",
                 "k-2": "Check it with `ssh board uptime`; forward with ssh -L 8443:localhost:443 board."}
        value = "ssh -o BatchMode=yes admin@192.0.2.12 (alias edge; key in Vaultwarden)"
        self.assertEqual("ssh -o BatchMode=yes admin@192.0.2.12", assets.command_in(value, ["k-1"], texts))
        self.assertEqual("", assets.command_in("ssh root@192.0.2.12 (alias edge)", ["k-1"], texts))
        self.assertEqual("", assets.command_in("Over the VPN, then the web page", ["k-1"], texts))
        # Part of a longer command, or another case of a case-sensitive option, is not what the memory gives.
        self.assertEqual("", assets.command_in("ssh board", ["k-2"], texts))
        self.assertEqual("ssh board uptime", assets.command_in("ssh board uptime", ["k-2"], texts))
        self.assertEqual("ssh -L 8443:localhost:443 board", assets.command_in("ssh -L 8443:localhost:443 board", ["k-2"], texts))
        self.assertEqual("", assets.command_in("ssh -l 8443:localhost:443 board", ["k-2"], texts))
        quoting = {"k-3": 'Restart it with `ssh board"-prod" uptime` when asked.'}
        self.assertEqual("", assets.command_in("ssh board", ["k-3"], quoting))
        self.assertEqual("", assets.command_in('ssh  board"-prod" uptime', ["k-3"], quoting))
        self.assertEqual('ssh board"-prod" uptime', assets.command_in('ssh board"-prod" uptime', ["k-3"], quoting))
        # A how-to cell may describe a step in words; a command it shows must be given exactly.
        self.assertTrue(assets._commands_quoted("Forward the port, then open the page", ["k-2"], texts))
        self.assertFalse(assets._commands_quoted("Run `ssh board` first", ["k-2"], texts))

    def test_a_partial_project_answer_never_replaces_a_record(self) -> None:
        texts = {item["id"]: item["text"] for item in self.store.system_records(self.project)}
        answer = project_answer(self.ids)()
        del answer["gotchas"]
        self.assertIsNone(assets.clean(answer, set(texts), texts, "", "project"))
        answer = project_answer(self.ids)()
        answer["fields"]["status"] = "Live"
        self.assertIsNone(assets.clean(answer, set(texts), texts, "", "project"))

    def test_a_project_value_whose_memories_were_retired_is_not_shown(self) -> None:
        self.fill(FakeEngine(project_answer(self.ids)))
        about, decision, howto = self.ids
        record = self.store.system(self.project)["asset"]
        shown = assets.supported(record, {about, howto})
        self.assertEqual([], shown["decisions"])
        self.assertEqual(["Mobile subtasks", "Older work", "Undated but cited"], [row["what"] for row in shown["now"]])
        self.assertIsNone(assets.supported(record, set()))

    def test_a_failed_call_writes_nothing_once_the_turn_is_lost(self) -> None:
        answers = iter([True, False])
        engine = FakeEngine(error=ExtractionError("the answer did not parse"))
        report = self.fill(engine, still_ours=lambda: next(answers))
        self.assertEqual((1, 0), (report.calls, report.failed))
        self.assertIn("turn", report.blocked)
        self.assertIsNone(self.store.get_meta(assets.SKIPS_KEY))

    def test_a_re_filed_project_that_fails_twice_is_settled_and_its_old_record_stays_hidden(self) -> None:
        self.fill(FakeEngine(project_answer(self.ids)))
        system = self.store.system(self.project)
        self.store.upsert_system(system_id=self.project, name=system["name"], area=system["area"], kind="software",
                                 aliases=[], now=PROJECT_NOW)
        failing = FakeEngine(error=ExtractionError("the answer did not parse"))
        for _ in range(2):
            assets.fill_records(self.store, failing, budget=3, clock=lambda: PROJECT_NOW)
        self.assertNotIn(self.project, [item[0]["id"] for item in assets.due(self.store)])
        self.assertFalse(assets.matches(self.store.system(self.project)))

    def test_moving_a_memory_between_own_and_named_changes_a_project_fingerprint(self) -> None:
        records = self.store.system_records(self.project)
        self.assertNotEqual(assets.fingerprint(records, [], "project"),
                            assets.fingerprint(records[1:], records[:1], "project"))

    def test_rotation_brings_in_a_part_the_most_used_memories_leave_out(self) -> None:
        records = [{"id": f"k-{index:010d}", "created_at": f"2025-{1 + index // 28 % 12:02d}-{1 + index % 28:02d}T00:00:00Z",
                    "confirmed_at": None, "recall_count": 50, "verification": "observed", "facet": "howto"}
                   for index in range(400)]
        rare = {"id": "k-9999999999", "created_at": "2025-01-01T00:00:00Z", "confirmed_at": None,
                "recall_count": 0, "verification": "unverified", "facet": "lesson"}
        chosen = {item["id"] for item in assets._window([rare, *records], assets.PROJECT_MEMORIES,
                                                         assets.PROJECT_NEWEST, assets.PROJECT_DECIDED)}
        self.assertIn(rare["id"], chosen)
        # An asset's window takes the most used: the rare part is left out there.
        self.assertNotIn(rare["id"], {item["id"] for item in assets._chosen([rare, *records])})

    def test_a_command_is_shown_only_while_a_memory_gives_it_verbatim(self) -> None:
        about, decision, howto = self.ids
        record = {"format": 1, "profile": "project", "summary": "Board", "fields": {
            "admin_access": {"value": "ssh admin@192.0.2.12", "as_of": "", "older": "", "cite": [howto, about]}},
            **{table: [] for table in assets.PROJECT_TABLES}}
        record["howto"] = [{"task": "Reach it", "how": "`ssh admin@192.0.2.12`", "cite": [howto, about]}]
        texts = {howto: "Agents use `ssh admin@192.0.2.12` for Board project.", about: "Board project is a web app."}
        shown = assets.supported(record, {howto, about}, texts)
        self.assertIn("admin_access", shown["fields"])
        self.assertEqual(1, len(shown["howto"]))
        # The memory that gave the command is retired; the other citation does not give it.
        self.assertIsNone(assets.supported(record, {about}, {about: texts[about]}))

    def test_a_large_project_shows_its_newest_memories_and_stated_decisions(self) -> None:
        records = [{"id": f"k-{index:010d}", "created_at": f"2026-{1 + index // 28:02d}-{1 + index % 28:02d}T00:00:00Z",
                    "confirmed_at": None, "recall_count": 9 if index >= 100 else 0, "verification": "unverified",
                    "facet": "howto"} for index in range(300)]
        records[3] = {**records[3], "verification": "user_stated", "facet": "decision"}
        chosen = {item["id"] for item in assets._window(records, assets.PROJECT_MEMORIES, assets.PROJECT_NEWEST,
                                                         assets.PROJECT_DECIDED)}
        self.assertEqual(assets.PROJECT_MEMORIES, len(chosen))
        self.assertIn(records[3]["id"], chosen)
        self.assertTrue({record["id"] for record in records[-assets.PROJECT_NEWEST:]} <= chosen)


class ProjectPageTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        store, memory = self.memory()
        try:
            self.host, _ = add_system(store, memory, "saltbox-node", [("saltbox-node hosts web apps.", "about"),
                                                                      ("Reach saltbox-node over ssh.", "access")])
            self.project, self.ids = add_system(store, memory, "Board project", [
                ("Board project is a task board web app.", "about"),
                ("The owner decided Board project uses the ELD schedule.", "decision"),
                ("Board project deploys to saltbox-node with release.py.", "howto"),
            ], kind="project")
            assets.fill_records(store, FakeEngine(project_answer(self.ids)), budget=1, profiles=("project",),
                                clock=lambda: PROJECT_NOW)
        finally:
            store.close()

    def test_a_project_record_shows_panels_tables_and_sources(self) -> None:
        status, page, _ = self.request("GET", f"/api/inventory/{self.project}")
        self.assertEqual(200, status)
        self.assertTrue(page["project"] and page["filled"])
        self.assertEqual(["Project", "Access"], [panel["title"] for panel in page["panels"]])
        self.assertEqual(("What it is for", "Task boards for the team", [1]),
                         tuple(page["panels"][0]["rows"][0][key] for key in ("label", "value", "sources")))
        tables = {table["id"]: table for table in page["tables"]}
        self.assertEqual(["now", "decisions", "systems", "howto"], list(tables))
        self.assertEqual(["Date", "Decision", "Why"], tables["decisions"]["columns"])
        self.assertEqual(["2026-12-11", "Use the ELD schedule", "The owner chose it"], tables["decisions"]["rows"][0]["cells"])
        self.assertEqual(3, len(page["sources"]))

    def test_search_finds_a_project_by_a_table_row(self) -> None:
        _, found, _ = self.request("GET", "/api/inventory?search=ELD%20schedule")
        self.assertEqual([("Board project", "Your decisions")],
                         [(row["name"], row["matched"]["label"]) for row in found["rows"]])

    def test_list_search_and_page_hide_a_url_once_its_exact_memory_is_retired(self) -> None:
        store, memory = self.memory()
        try:
            about, decision, howto = self.ids
            web = memory.remember("Board project is served at https://board.example.net/ for the team.",
                                  source="observed").record.id
            store.set_note(web, headline="web", system_id=self.project, facet="where", written_by="catalog", now=NOW)
            near = memory.remember("Board project's test mode is https://board.example.net/?mode=test only.",
                                   source="observed").record.id
            store.set_note(near, headline="near", system_id=self.project, facet="where", written_by="catalog", now=NOW)
            record = dict(store.system(self.project)["asset"])
            record["fields"] = {**record["fields"], "web_address": {
                "value": "https://board.example.net/", "as_of": "", "older": "", "cite": [web, near, decision]}}
            store.set_system_asset(self.project, asset=json.dumps(record), asset_from="p1:x", now=NOW)
            store.connection.commit()
        finally:
            store.close()
        _, listed, _ = self.request("GET", "/api/inventory")
        self.assertEqual("https://board.example.net/",
                         next(row for row in listed["rows"] if row["id"] == self.project)["hostname"])
        store, _ = self.memory()
        try:
            store.connection.execute("UPDATE records SET status = 'retired' WHERE id = ?", (web,))
            store.connection.commit()
        finally:
            store.close()
        _, listed, _ = self.request("GET", "/api/inventory")
        self.assertEqual("", next(row for row in listed["rows"] if row["id"] == self.project)["hostname"])
        _, found, _ = self.request("GET", "/api/inventory?search=board.example.net")
        self.assertEqual([], [row["id"] for row in found["rows"] if row["id"] == self.project])
        _, page, _ = self.request("GET", f"/api/inventory/{self.project}")
        self.assertNotIn("web_address", [row["key"] for panel in page["panels"] for row in panel["rows"]])

    def test_a_record_of_another_kind_is_not_shown(self) -> None:
        store, _ = self.memory()
        try:
            system = store.system(self.project)
            store.upsert_system(system_id=self.project, name=system["name"], area=system["area"], kind="software",
                                aliases=[], now=PROJECT_NOW)
        finally:
            store.close()
        status, page, _ = self.request("GET", f"/api/inventory/{self.project}")
        self.assertEqual(200, status)
        self.assertFalse(page["filled"])
        self.assertEqual([], [row for panel in page["panels"] for row in panel["rows"] if row.get("sources")])


if __name__ == "__main__":
    unittest.main()
