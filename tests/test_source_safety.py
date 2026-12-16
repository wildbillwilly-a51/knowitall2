"""Regression tests from the review of phase 1 (docs/source-identity-design.md): stale or cross-site evidence never
joins, suspension is visible wherever the evidence is, a moved recipe link survives export and import, an unread
follow-up retires nothing, a restored database keeps the server's ownership, an unchanged poll writes no record,
and a failed poll between two sightings starts the count again. Synthetic data only."""

import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

import _support  # noqa: F401  (puts src on the path)
from test_source_evidence import RECIPE, FakeVCenter
from test_sources import TOKEN, FakeLibreNMS

from knowitall2 import sources, sync
from knowitall2.paths import database_path
from knowitall2.server import exchange, open_store
from knowitall2.sources import evidence, identity, librenms, resolve
from knowitall2.store import Store

NOW = "2026-12-15T12:00:00Z"
MOMENT = datetime(2026, 12, 15, 12, 5, tzinfo=timezone.utc)


class Home(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "home")})
        self.environment.start()
        self.store = Store.open(database_path())
        sync.set_tracking(self.store, True)

    def tearDown(self):
        self.store.close()
        self.environment.stop()
        self.temporary.cleanup()


class ResolverEvidenceTests(Home):
    """Two links, one record each, sharing an SMBIOS UUID: joined in one scope and one site. Values that are not
    current (a link that has not polled recently, a part not read now, a record the last poll did not see) still
    say what a machine is (phase 2: a source that stops answering must not split every machine it reports), and a
    join resting on them says so."""

    DATED = " (from the last values read)"

    def build(self, *, site_a="", site_b="", complete_at=NOW, part="", unread=()):
        with self.store.transaction():
            for link, site in (("src-0000000a", site_a), ("src-0000000b", site_b)):
                data = {"fields": {"type": "Virtual machine"}, "kind": "server"}
                if site:
                    data["site"] = site
                if link == "src-0000000b" and unread:
                    data["unread"] = list(unread)
                self.store.put_observation(observation_id=f"obs-{link}", source="http", origin=link, name="box",
                                           system_id=None, data=json.dumps(data), changed_at=NOW, seen_at=NOW)
                identity._upsert(self.store, "source_links", {
                    "id": link, "label": link[-1], "kind": "librenms", "scope": "lab", "interval_minutes": 30,
                    "revision": "r", "reviewed": "r", "poll": 3, "complete_at": complete_at, "coverage": "{}",
                    "failing": "[]", "error": None, "updated_at": NOW})
                identity._upsert(self.store, "source_bindings", {
                    "id": f"sb-{link}", "link_id": link, "record_set": "vms", "native_key": "1", "generation": 1,
                    "observation_id": f"obs-{link}", "system_id": None, "decision": None, "reason": "",
                    "first_seen_at": NOW, "inactive_at": None, "updated_at": NOW})
                identity._upsert(self.store, "identifiers", {
                    "id": f"idf-{link}", "binding_id": f"sb-{link}", "type": "smbios_uuid",
                    "value": "42000000-1111-2222-3333-444455556666", "carried": "",
                    "part": part if link == "src-0000000b" else "", "first_seen_at": NOW, "suspended_at": None,
                    "gone_at": None, "updated_at": NOW})

    def joins(self, now=MOMENT):
        return resolve.resolve(self.store, now=now)["joins"]

    def test_current_evidence_in_one_scope_and_site_joins(self):
        self.build()
        self.assertEqual(1, len(self.joins()))

    def test_a_link_that_has_not_polled_recently_joins_on_its_last_values_and_says_so(self):
        self.build()
        [current] = self.joins()
        self.assertFalse(any(self.DATED in reason for reason in current["because"]))
        [later] = self.joins(MOMENT + timedelta(hours=3))
        self.assertTrue(all(reason.endswith(self.DATED) for reason in later["because"]))

    def test_records_at_different_sites_never_join(self):
        self.build(site_a="north", site_b="south")
        self.assertEqual([], self.joins())

    def test_a_strong_identifier_from_a_part_not_read_now_joins_and_says_so(self):
        self.build(part="detail", unread=["detail"])
        [join] = self.joins()
        self.assertTrue(all(reason.endswith(self.DATED) for reason in join["because"]))

    def test_a_suspended_identifier_joins_nothing_on_any_computer(self):
        self.build()
        with self.store.transaction():
            self.store.connection.execute("UPDATE identifiers SET suspended_at = ? WHERE id = 'idf-src-0000000b'", (NOW,))
        self.assertEqual([], self.joins())

    def test_an_address_is_never_a_serial(self):
        for value in ("192.0.2.38", "00:50:56:00:00:01", "005056000001", "10.20.30"):
            self.assertIsNone(evidence.serial(value))

    def test_the_report_runs_on_every_computer(self):
        # Phase 2: every computer works out the same machines from the synced evidence, so the report is not kept
        # to the computer that polls (what waits for a second poll is synced as suspended identifiers).
        from argparse import Namespace

        from knowitall2.sources import command

        with mock.patch("knowitall2.connected.is_connected", return_value=True), \
                mock.patch("sys.stdout") as printed:
            self.assertEqual(0, command.run(Namespace(source_action="machines", json=False)))
        self.assertIn("Nothing was changed.", "".join(call.args[0] for call in printed.write.call_args_list))


class MovingRecipeLinksTests(Home):
    def setUp(self):
        super().setUp()
        self.fake = FakeVCenter()

    def tearDown(self):
        self.fake.close()
        super().tearDown()

    def test_a_vcenter_link_with_the_new_recipe_and_one_from_before_both_move(self):
        item = sources.add("http", self.fake.url, "Lab vCenter", {"type": "none"})
        sources.set_plan(self.store, item["id"], json.loads(RECIPE.read_text(encoding="utf-8")))
        exported = sources.export_link(item["id"])
        legacy = json.loads(json.dumps(exported))
        for request in legacy["plan"]["requests"]:
            request.pop("unknown_on", None)
        for record in legacy["plan"]["records"]:
            for key in ("identifiers", "classes", "relations"):
                record.pop(key, None)
        legacy["id"], legacy["url"] = "src-0000beef", legacy["url"] + "/legacy"
        other = self.root / "server-home"
        with mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(other)}):
            staged = sources.import_link(exported)
            self.assertEqual(exported["plan"], staged["plan"])          # checked again, unchanged
            self.assertFalse(staged["enabled"])
            self.assertEqual("legacy", sources.import_link(legacy)["url"].rsplit("/", 1)[1])
            server = Store.open(database_path())
            try:
                # A staged link is never polled by linking it again: it waits until it is enabled.
                with self.assertRaises(sources.SourceError):
                    sources.set_plan(server, item["id"], json.loads(RECIPE.read_text(encoding="utf-8")))
                self.assertEqual([], server.observations())
            finally:
                server.close()

    def test_a_record_set_read_from_a_follow_up_is_not_retired_when_a_parent_could_not_be_read(self):
        plan = {"recipe": 1, "label": "Lab", "requests": [
            {"name": "hosts", "path": "/api/vcenter/host", "format": "json", "items": "$"},
            {"name": "host_vms", "for_each": "hosts", "path": "/api/vcenter/vm", "params": {"hosts": "{host}"},
             "format": "json", "items": "$", "unknown_on": [503]}],
            "records": [{"set": "placed", "from": "host_vms", "kind": "server", "key": "{vm}", "name": "{name}"}]}
        item = sources.add("http", self.fake.url, "Lab", {"type": "none"})
        sources.set_plan(self.store, item["id"], plan)
        self.assertEqual(2, len(self.store.observations()))
        handler = self.fake.server.RequestHandlerClass
        original = handler.do_GET

        def busy(request):
            if urlsplit(request.path).path == "/api/vcenter/vm":
                return request.reply(503, {"error_type": "SERVICE_UNAVAILABLE"})
            return original(request)

        handler.do_GET = busy
        report = sources.poll_one(self.store, sources.link(item["id"]))
        self.assertEqual((None, 0), (report.error, report.gone))
        self.assertTrue(all(row["gone_at"] is None for row in self.store.observations()))
        self.assertIn("set:placed", json.loads(identity.heartbeats(self.store)[0]["failing"]))


class PollWritesTests(Home):
    def setUp(self):
        super().setUp()
        self.fake = FakeLibreNMS()
        self.item = sources.add("librenms", self.fake.url, "Lab LibreNMS")
        sources.set_credential(self.item["id"], TOKEN)
        sources.set_plan(self.store, self.item["id"], librenms.CONNECTOR.suggested_plan())

    def tearDown(self):
        self.fake.close()
        super().tearDown()

    def rows(self):
        return [tuple(row) for row in self.store.connection.execute("SELECT * FROM observations ORDER BY id")]

    def test_an_unchanged_poll_writes_no_record_at_all(self):
        before = self.rows()
        self.assertIsNone(sources.poll_one(self.store, sources.link(self.item["id"])).error)
        self.assertEqual(before, self.rows())

    def test_a_failed_poll_between_two_sightings_starts_the_count_again(self):
        handler = self.fake.server.RequestHandlerClass
        original = handler.do_GET
        state = {"fail": False}

        def moved(request):
            if state["fail"] and request.path.startswith("/api/v0/devices?") or (
                    state["fail"] and urlsplit(request.path).path == "/api/v0/devices"):
                return request.reply(200, {"status": "ok"})
            if request.path.startswith("/api/v0/devices/1/ip"):
                return request.reply(200, {"status": "ok", "addresses": [
                    {"ipv4_address": "192.0.2.42", "ipv4_prefixlen": 24, "port_id": 11},
                    {"ipv4_address": "203.0.113.9", "ipv4_prefixlen": 24, "port_id": 12}]})
            return original(request)

        handler.do_GET = moved
        poll = lambda: sources.poll_one(self.store, sources.link(self.item["id"]))  # noqa: E731
        vault = lambda: next(row for row in self.store.observations() if row["name"] == "vault-node")  # noqa: E731
        poll()
        state["fail"] = True
        self.assertIsNotNone(poll().error)
        state["fail"] = False
        poll()
        self.assertEqual("198.51.100.7/24", vault()["data"]["fields"]["other_addresses"])
        poll()
        self.assertEqual("203.0.113.9/24", vault()["data"]["fields"]["other_addresses"])


class OwnershipAfterRestoreTests(Home):
    def test_a_database_put_back_from_before_the_move_still_keeps_the_servers_records(self):
        server = open_store(self.root / "server.db")
        try:
            # The server polls this link (its own list of links says so), but its database came from a backup made
            # before the move, so it has no heartbeat for it yet.
            sources._save_links([{"id": "src-0000000a", "type": "librenms", "name": "Lab", "url": "https://x",
                                  "plan": None, "enabled": True}])
            row = {"id": "obs-a", "source": "librenms", "origin": "src-0000000a", "name": "vault-node",
                   "system_id": None, "data": "{}", "changed_at": NOW, "seen_at": None, "gone_at": None}
            answer = exchange.apply_operations(server, "c-a", [
                {"op_id": "op-1", "table": "observations", "key": "obs-a", "op": "upsert", "row": row}], now=NOW)[0]
            self.assertEqual("rejected", answer["result"])
            sources._save_links([{"id": "src-0000000a", "type": "librenms", "name": "Lab", "url": "https://x",
                                  "plan": None, "enabled": False}])   # staged: still the computer's
            answer = exchange.apply_operations(server, "c-a", [
                {"op_id": "op-2", "table": "observations", "key": "obs-a", "op": "upsert", "row": row}], now=NOW)[0]
            self.assertEqual("applied", answer["result"])
        finally:
            server.close()

    def test_a_connected_computer_queues_nothing_it_cannot_run(self):
        fake = FakeLibreNMS()
        try:
            item = sources.add("librenms", fake.url)
            sources.set_credential(item["id"], TOKEN)
            with mock.patch("knowitall2.connected.is_connected", return_value=True):
                for call in (lambda: sources.queue_plan(item["id"], librenms.CONNECTOR.suggested_plan()),
                             lambda: sources.request_poll(item["id"])):
                    with self.assertRaises(sources.SourceError):
                        call()
        finally:
            fake.close()


class CoverageTests(ResolverEvidenceTests):
    """Records kept but not seen by the last poll, or of a set it could not read whole, are not current evidence."""

    def test_a_record_kept_but_not_seen_joins_on_its_last_values_and_says_so(self):
        self.build()
        with self.store.transaction():
            self.store.connection.execute("UPDATE source_links SET coverage = ? WHERE id = 'src-0000000b'",
                                          (json.dumps({"sets": {}, "unseen": ["obs-src-0000000b"], "unseen_count": 1}),))
        [join] = self.joins()
        self.assertTrue(all(reason.endswith(self.DATED) for reason in join["because"]))

    def test_a_set_not_read_whole_joins_on_its_last_values_and_says_so(self):
        self.build()
        with self.store.transaction():
            self.store.connection.execute("UPDATE source_links SET failing = ? WHERE id = 'src-0000000b'",
                                          (json.dumps(["set:vms"]),))
        [join] = self.joins()
        self.assertTrue(all(reason.endswith(self.DATED) for reason in join["because"]))

    def test_the_coverage_digest_is_the_same_on_a_copy_and_changes_with_what_it_covers(self):
        self.build()
        first = identity.coverage_digest(self.store, "src-0000000b")
        target = self.root / "copy.db"
        self.store.connection.execute("VACUUM INTO ?", (str(target),))
        copy = Store.open(target)
        try:
            self.assertEqual(first, identity.coverage_digest(copy, "src-0000000b"))
        finally:
            copy.close()
        with self.store.transaction():
            self.store.connection.execute("UPDATE identifiers SET suspended_at = ? WHERE id = 'idf-src-0000000b'", (NOW,))
        self.assertNotEqual(first, identity.coverage_digest(self.store, "src-0000000b"))


class GenerationTests(PollWritesTests):
    def binding(self, key):
        return next(row for row in identity.bindings(self.store) if row["native_key"] == key
                    and row["inactive_at"] is None)

    def test_a_serial_that_went_missing_and_came_back_different_is_a_new_machine_with_nothing_inherited(self):
        poll = lambda: sources.poll_one(self.store, sources.link(self.item["id"]))  # noqa: E731
        self.fake.devices[1]["version"] = "16.9.1"
        poll()   # a spec change: a history line for the first machine
        switch = next(row for row in self.store.observations() if row["name"] == "core-sw")
        self.assertTrue(switch["data"]["history"])
        del self.fake.devices[1]["serial"]
        poll()
        poll()   # missing twice: gone
        self.assertEqual(1, self.binding("2")["generation"])
        self.fake.devices[1]["serial"] = "FOC999"
        poll()
        self.assertEqual(2, self.binding("2")["generation"])
        switch = next(row for row in self.store.observations() if row["name"] == "core-sw")
        self.assertEqual([], switch["data"]["history"])
        self.assertFalse(identity.pending(self.store, switch["id"]))

    def test_a_dropped_set_or_filter_never_retires_what_it_no_longer_reads(self):
        plan = librenms.CONNECTOR.suggested_plan()
        self.fake.devices[1]["disabled"] = 1     # skipped by the plan from now on: a filter, not a disappearance
        for _ in range(3):
            self.assertIsNone(sources.poll_one(self.store, sources.link(self.item["id"])).error)
        switch = next(row for row in self.store.observations() if row["name"] == "core-sw")
        # Seen under this plan before, so a complete poll of its set does retire it: the filter is the plan's own.
        self.assertIsNotNone(switch["gone_at"])
        changed = {**plan, "details": ["sysDescr"]}
        del self.fake.devices[0]
        sources.set_plan(self.store, self.item["id"], changed)
        sources.poll_one(self.store, sources.link(self.item["id"]))
        vault = next(row for row in self.store.observations() if row["name"] == "vault-node")
        self.assertIsNone(vault["gone_at"])      # last seen under the previous plan: proves nothing
        self.assertIn(vault["id"], identity.coverage(identity.heartbeats(self.store)[0])["unseen"])

    def test_the_inventory_shows_when_the_link_last_completed_a_poll(self):
        from knowitall2.app import assets

        with self.store.transaction():
            self.store.connection.execute("UPDATE source_links SET complete_at = '2030-01-01T00:00:00Z'")
        row = next(row for row in self.store.observations() if row["name"] == "vault-node")
        self.assertEqual("2030-01-01T00:00:00Z", assets.device(self.store, row["id"])["monitored"][0]["seen_at"])

    def test_a_failed_first_poll_of_a_new_plan_counts_as_an_attempt(self):
        before = sources.status()[self.item["id"]]["attempt"]
        self.fake.devices_answer = {"status": "ok"}
        with self.assertRaises(sources.SourceError):
            sources.set_plan(self.store, self.item["id"], librenms.CONNECTOR.suggested_plan())
        self.assertEqual(before + 1, sources.status()[self.item["id"]]["attempt"])

    def test_another_librenms_404_is_unknown(self):
        handler = self.fake.server.RequestHandlerClass
        original = handler.do_GET

        def missing(request):
            if request.path.startswith("/api/v0/devices/1/ip"):
                return request.reply(404, {"status": "error", "message": "No device found"})
            return original(request)

        handler.do_GET = missing
        sources.poll_one(self.store, sources.link(self.item["id"]))
        vault = next(row for row in self.store.observations() if row["name"] == "vault-node")
        self.assertIn("addresses", vault["data"]["unread"])


class LastRoundTests(GenerationTests):
    """The third review round: a replaced machine keeps its history, the Inventory's poll time is only for what the
    poll covered on a copy that holds it, and a clone hidden from the last poll still vetoes a join."""

    def test_the_replaced_machine_keeps_its_record_and_history(self):
        poll = lambda: sources.poll_one(self.store, sources.link(self.item["id"]))  # noqa: E731
        self.fake.devices[1]["version"] = "16.9.1"
        poll()
        self.fake.devices[1]["serial"] = "FOC999"
        poll()
        old = next(row for row in identity.bindings(self.store) if row["native_key"] == "2" and row["generation"] == 1)
        kept = self.store.observation(old["observation_id"])
        self.assertIsNotNone(kept["gone_at"])
        self.assertTrue(any("Version" in line["text"] or "Operating system" in line["text"]
                            for line in kept["data"]["history"]))
        current = self.store.observation(self.binding("2")["observation_id"])
        self.assertIsNone(current["gone_at"])
        self.assertEqual([], current["data"]["history"])

    def test_the_inventory_poll_time_is_only_for_covered_records_on_a_matching_copy(self):
        from knowitall2.app import assets

        with self.store.transaction():
            beat = identity.heartbeats(self.store)[0]
            covered = identity.coverage(beat)
            vault = next(row for row in self.store.observations() if row["name"] == "vault-node")
            covered["unseen"] = [vault["id"]]
            self.store.connection.execute("UPDATE source_links SET complete_at = '2030-01-01T00:00:00Z', coverage = ?",
                                          (json.dumps(covered),))
        printer = next(row for row in self.store.observations() if row["name"] == "printer")
        self.assertEqual("2030-01-01T00:00:00Z", assets.device(self.store, printer["id"])["monitored"][0]["seen_at"])
        self.assertNotEqual("2030-01-01T00:00:00Z", assets.device(self.store, vault["id"])["monitored"][0]["seen_at"])
        # A copy that does not hold what the heartbeat covered (a row not synced yet) shows no fresh time.
        with self.store.transaction():
            self.store.connection.execute("UPDATE observations SET data = '{}' WHERE id = ?", (printer["id"],))
        self.assertNotEqual("2030-01-01T00:00:00Z", assets.device(self.store, printer["id"])["monitored"][0]["seen_at"])


class HiddenCloneTests(ResolverEvidenceTests):
    def test_a_clone_the_last_poll_did_not_see_still_vetoes_the_join(self):
        self.build()
        with self.store.transaction():
            # A second record of link a holds the same UUID, but a filter hid it from the last poll.
            self.store.put_observation(observation_id="obs-hidden", source="http", origin="src-0000000a", name="clone",
                                       system_id=None, data=json.dumps({"kind": "server", "fields": {}}),
                                       changed_at=NOW, seen_at=NOW)
            identity._upsert(self.store, "source_bindings", {
                "id": "sb-hidden", "link_id": "src-0000000a", "record_set": "vms", "native_key": "2",
                "generation": 1, "revision": "r", "observation_id": "obs-hidden", "system_id": None, "decision": None,
                "reason": "", "first_seen_at": NOW, "inactive_at": None, "updated_at": NOW})
            identity._upsert(self.store, "identifiers", {
                "id": "idf-hidden", "binding_id": "sb-hidden", "type": "smbios_uuid",
                "value": "42000000-1111-2222-3333-444455556666", "carried": "", "part": "", "first_seen_at": NOW,
                "suspended_at": None, "gone_at": None, "updated_at": NOW})
            self.store.connection.execute("UPDATE source_links SET coverage = ? WHERE id = 'src-0000000a'",
                                          (json.dumps({"sets": {}, "unseen": ["obs-hidden"], "unseen_count": 1}),))
        self.assertEqual([], self.joins())


if __name__ == "__main__":
    unittest.main()


class FinalReviewTests(ResolverEvidenceTests):
    """The review of the last three fixes: a clone still contradicts, an overflowing unseen list vouches for no
    record, what is gone is not covered, and an asset page reads one snapshot."""

    UUID = "42000000-1111-2222-3333-444455556666"

    def add(self, link, key, kind, value, *, gone=False, inactive=False):
        observation = f"obs-{link}-{key}"
        with self.store.transaction():
            self.store.put_observation(observation_id=observation, source="http", origin=link, name=f"rec{key}",
                                       system_id=None, data=json.dumps({"kind": "server", "fields": {}}),
                                       changed_at=NOW, seen_at=NOW)
            if gone:
                self.store.set_observation_gone(observation, gone_at=NOW)
            identity._upsert(self.store, "source_bindings", {
                "id": f"sb-{link}-{key}", "link_id": link, "record_set": "vms", "native_key": key, "generation": 1,
                "revision": "r", "observation_id": observation, "system_id": None, "decision": None, "reason": "",
                "first_seen_at": NOW, "inactive_at": NOW if inactive else None, "updated_at": NOW})
            identity._upsert(self.store, "identifiers", {
                "id": f"idf-{link}-{key}", "binding_id": f"sb-{link}-{key}", "type": kind, "value": value,
                "carried": "", "part": "", "first_seen_at": NOW, "suspended_at": None, "gone_at": None,
                "updated_at": NOW})

    def serial(self, link, value):
        with self.store.transaction():
            identity._upsert(self.store, "identifiers", {
                "id": f"idf-serial-{link}", "binding_id": f"sb-{link}", "type": "serial", "value": value,
                "carried": "", "part": "", "first_seen_at": NOW, "suspended_at": None, "gone_at": None,
                "updated_at": NOW})

    def test_a_cloned_serial_still_keeps_records_with_different_serials_apart(self):
        self.build()
        self.serial("src-0000000a", "SYNTH-SERIAL-A")
        self.serial("src-0000000b", "SYNTH-SERIAL-B")
        self.assertEqual([], self.joins())
        # Another record of link a, hidden from the last poll, holds the same serial: a clone proves nothing, but the
        # UUID must still not join two machines that report different serials.
        self.add("src-0000000a", "9", "serial", "SYNTH-SERIAL-A")
        with self.store.transaction():
            self.store.connection.execute("UPDATE source_links SET coverage = ? WHERE id = 'src-0000000a'",
                                          (json.dumps({"sets": {}, "unseen": ["obs-src-0000000a-9"],
                                                       "unseen_count": 1}),))
        self.assertEqual([], self.joins())
        self.assertTrue(any("different serials" in conflict["reason"]
                            for conflict in resolve.resolve(self.store, now=MOMENT)["conflicts"]))

    def lent(self, coverage):
        from knowitall2.app import assets

        digest = identity.coverage_digest(self.store, "src-0000000b")
        with self.store.transaction():
            self.store.connection.execute(
                "UPDATE source_links SET complete_at = '2030-01-01T00:00:00Z', coverage = ?, coverage_digest = ? "
                "WHERE id = 'src-0000000b'", (json.dumps(coverage), digest))
        return assets.device(self.store, "obs-src-0000000b")["monitored"][0]["seen_at"] == "2030-01-01T00:00:00Z"

    def test_a_heartbeat_whose_unseen_list_overflowed_vouches_for_no_record(self):
        self.build()
        self.assertTrue(self.lent({"sets": {}, "unseen": [], "unseen_count": 0}))
        self.assertFalse(self.lent({"sets": {}, "unseen": ["obs-other"], "unseen_count": 2}))

    def test_what_is_gone_is_not_covered_by_the_digest(self):
        self.build()
        before = identity.coverage_digest(self.store, "src-0000000b")
        # A replaced machine's archive (gone, inactive binding) that a restored server no longer holds.
        self.add("src-0000000b", "7", "serial", "SYNTH-OLD", gone=True, inactive=True)
        self.assertEqual(before, identity.coverage_digest(self.store, "src-0000000b"))
        # A record that appeared after the backup and then went gone: its binding stays active.
        self.add("src-0000000b", "6", "serial", "SYNTH-GONE", gone=True)
        self.assertEqual(before, identity.coverage_digest(self.store, "src-0000000b"))
        self.add("src-0000000b", "8", "serial", "SYNTH-NEW")
        self.assertNotEqual(before, identity.coverage_digest(self.store, "src-0000000b"))

    def test_a_snapshot_does_not_see_a_poll_that_commits_meanwhile(self):
        self.build()
        other = Store.open(database_path())
        try:
            with self.store.snapshot():
                first = self.store.observation("obs-src-0000000b")["data"]
                with other.transaction():
                    other.connection.execute("UPDATE observations SET data = '{\"kind\": \"server\"}' "
                                             "WHERE id = 'obs-src-0000000b'")
                self.assertEqual(first, self.store.observation("obs-src-0000000b")["data"])
            self.assertNotEqual(first, self.store.observation("obs-src-0000000b")["data"])
        finally:
            other.close()
