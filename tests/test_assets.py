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

    def test_the_list_has_one_row_for_each_asset_and_no_projects(self) -> None:
        status, data, _ = self.request("GET", "/api/inventory")
        self.assertEqual(200, status)
        self.assertEqual(["Forge service", "vault-node"], [row["name"] for row in data["rows"]])
        host = data["rows"][1]
        self.assertEqual(("Virtual machine", "192.0.2.42", "Ubuntu 24.04", "servers"),
                         (host["type"], host["ip"], host["os"], host["shelf"]))
        self.assertEqual("vault-node (VM)", data["rows"][0]["runs_on"])
        self.assertEqual({"servers": 1, "services": 1, "devices": 0, "software": 0},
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


if __name__ == "__main__":
    unittest.main()
