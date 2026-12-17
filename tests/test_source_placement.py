"""What software runs on (docs/source-identity-design.md, phase 2): never from a name or an address coinciding;
proposed from a cited "Runs on" field, checked by an agent, recorded as an assertion every computer reads."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _support import Clock

from knowitall2 import catalog, review
from knowitall2.memory import Memory
from knowitall2.sources import assertions, identity, placement, resolve
from knowitall2.store import Store


class PlacementTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.environment = mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(Path(self.temporary.name) / "home")})
        self.environment.start()
        self.store = Store.in_memory()
        self.clock = Clock("2026-12-16T12:00:00Z")
        self.memory = Memory(self.store, agent="codex", clock=self.clock)
        resolve.forget_cached()
        self.nvr = self.add_machine("nvr01", "198.51.100.38", key="1")
        self.hypervisor = self.system("hv1", "server", aliases=("198.51.100.2",))
        self.cited = self.memory.remember("Frigate runs in Docker on the nvr01 VM, which is on hv1.",
                                          source="observed", scope="global").record
        self.frigate = self.system("Frigate", "software", aliases=("Frigate NVR",))
        self.fill(self.frigate, "nvr01 VM on host hv1 (GPU passthrough)", [self.cited.id])

    def tearDown(self) -> None:
        self.store.close()
        self.environment.stop()
        self.temporary.cleanup()

    def add_machine(self, name, address, *, key):
        now = self.clock()
        link, observation = "src-test", f"obs-test{key}"
        binding = identity.binding_id(link, "vms", key, 1)
        with self.store.transaction():
            self.store.put_observation(observation_id=observation, source="http", origin=link, name=name,
                                       system_id=None, data=json.dumps({"fields": {"ip": address}, "kind": "server"}),
                                       changed_at=now, seen_at=now)
            identity._upsert(self.store, "source_bindings", {
                "id": binding, "link_id": link, "record_set": "vms", "native_key": key, "generation": 1,
                "revision": "", "observation_id": observation, "system_id": None, "decision": None, "reason": "",
                "first_seen_at": now, "inactive_at": None, "updated_at": now})
            for kind, value in (("name", name), ("ip", address)):
                identity._upsert(self.store, "identifiers", {
                    "id": identity.identifier_id(binding, kind, value, ""), "binding_id": binding, "type": kind,
                    "value": value, "carried": "", "part": "", "first_seen_at": now, "suspended_at": None,
                    "gone_at": None, "updated_at": now})
        return binding

    def system(self, name, kind, *, aliases=()):
        system_id = catalog.system_id_for(name)
        self.store.upsert_system(system_id=system_id, name=name, area="Other", kind=kind, aliases=list(aliases),
                                 now=self.clock())
        return system_id

    def fill(self, system_id, runs_on, cites):
        asset = {"format": 1, "summary": "", "fields": {"runs_on": {"value": runs_on, "as_of": "", "older": "",
                                                                    "cite": cites}}}
        with self.store.transaction():
            self.store.set_system_asset(system_id, asset=json.dumps(asset), asset_from="", now=self.clock())

    def found(self):
        resolve.forget_cached()
        return placement.candidates(self.store, resolve.work(self.store))

    def test_the_machine_a_cited_runs_on_field_names_first_is_proposed(self) -> None:
        [candidate] = self.found()
        self.assertEqual((self.frigate, self.nvr), (candidate["software"]["id"], candidate["machine"]["side"]))
        self.assertEqual([self.cited.id], candidate["cites"])

    def test_nothing_is_proposed_without_a_cited_memory_that_names_the_machine(self) -> None:
        other = self.memory.remember("Frigate keeps two weeks of recordings.", source="observed",
                                     scope="global").record
        self.fill(self.frigate, "nvr01 VM", [other.id])
        self.assertEqual([], self.found())
        self.fill(self.frigate, "nvr01 VM", [])
        self.assertEqual([], self.found())
        self.fill(self.frigate, "a Docker host somewhere", [self.cited.id])
        self.assertEqual([], self.found())
        # A machine is never placed, nor software on itself: only software and services are.
        machine = self.system("nvr02", "server")
        self.fill(machine, "hv1", [self.cited.id])
        self.assertEqual([], self.found())

    def test_an_agent_check_becomes_placement_every_page_shows(self) -> None:
        counts = placement.keep_up(self.memory)
        self.assertEqual(1, counts["placement checks asked"])
        [task] = self.store.tasks(status="open", kind=placement.KIND)
        self.assertIn("Frigate", task["prompt"])
        self.assertIn("nvr01", task["prompt"])
        self.assertIn(task, review.offer_tasks(self.store, project_id=None, now=self.clock()))
        # Asked once: the next upkeep neither asks again nor closes it.
        self.assertEqual(0, placement.keep_up(self.memory)["placement checks asked"])
        unsure = review.settle_task(self.memory, task["id"], choice="runs_on", found="cannot reach it", certain=False)
        self.assertIn("stays open", unsure)
        answer = review.settle_task(self.memory, task["id"], choice="runs_on", certain=True,
                                    found="docker ps on nvr01 shows the frigate container")
        self.assertIn("Recorded", answer)
        self.assertEqual("done", self.store.task(task["id"])["status"])
        resolve.forget_cached()
        shown = placement.placed(self.store, resolve.work(self.store))
        [machine] = shown[f"on:{self.frigate}"]
        self.assertEqual("nvr01", machine["name"])
        self.assertIn("checked by codex", machine["summary"])
        self.assertEqual([self.frigate], [item["id"] for item in shown[f"here:{machine['id']}"]])
        self.assertEqual([], self.found())   # settled: not asked again
        from knowitall2.app import assets

        resolve.forget_cached()
        software_page = assets.record(self.store, self.frigate, {})
        self.assertEqual(["nvr01"], [item["name"] for item in software_page["placed_on"]])
        machine_page = assets.record(self.store, machine["id"], {})
        self.assertEqual(["Frigate"], [item["name"] for item in machine_page["placed_here"]])
        self.assertEqual({}, resolve._effective(resolve.assertions(self.store)))   # never a machine join

    def test_does_not_run_on_is_kept_and_never_asked_again(self) -> None:
        placement.keep_up(self.memory)
        [task] = self.store.tasks(status="open", kind=placement.KIND)
        review.settle_task(self.memory, task["id"], choice="does_not_run_on", certain=True,
                           found="frigate moved to another VM; nvr01 runs nothing")
        resolve.forget_cached()
        shown = placement.placed(self.store, resolve.work(self.store))
        self.assertEqual([f"not:{resolve.work(self.store).machine(self.nvr).id}", f"off:{self.frigate}"], list(shown))
        self.assertEqual(0, placement.keep_up(self.memory)["placement checks asked"])

    def test_an_answer_about_changed_evidence_is_not_applied(self) -> None:
        placement.keep_up(self.memory)
        [task] = self.store.tasks(status="open", kind=placement.KIND)
        self.fill(self.frigate, "hv1 directly", [self.cited.id])
        answer = review.settle_task(self.memory, task["id"], choice="runs_on", certain=True, found="saw it")
        self.assertIn("nothing was recorded", answer)
        self.assertEqual({}, placement.effective(self.store))
        counts = placement.keep_up(self.memory)
        self.assertEqual(1, counts["placement checks asked"])   # asked again, about hv1

    def test_only_software_is_placed_and_only_on_a_machine(self) -> None:
        with self.assertRaises(placement.PlacementError):
            placement.say(self.store, "runs_on", self.hypervisor, self.nvr, by="codex", now=self.clock())
        with self.assertRaises(placement.PlacementError):
            placement.say(self.store, "runs_on", self.frigate, self.system("Docker", "software"), by="codex",
                          now=self.clock())
        row = placement.say(self.store, "runs_on", self.frigate, self.hypervisor, by="codex", now=self.clock())
        again = placement.say(self.store, "not_runs_on", self.frigate, self.hypervisor, by="codex", now=self.clock())
        self.assertEqual([again["id"]], [item["id"] for item in placement.effective(self.store).values()])
        self.assertNotEqual(row["id"], again["id"])
        with self.assertRaises(assertions.AssertionError_):
            assertions.say(self.store, "same_as", self.nvr, self.frigate, by="codex", now=self.clock())

    def settle_first(self, choice="runs_on", found="docker ps on nvr01 shows the frigate container"):
        placement.keep_up(self.memory)
        [task] = self.store.tasks(status="open", kind=placement.KIND)
        return review.settle_task(self.memory, task["id"], choice=choice, certain=True, found=found)

    def shown(self):
        resolve.forget_cached()
        return placement.placed(self.store, resolve.work(self.store))

    def test_a_machine_replaced_under_the_same_name_does_not_inherit_what_was_checked(self) -> None:
        known = self.system("nvr01", "server", aliases=("198.51.100.38",))   # attached to the record by name
        self.settle_first()
        self.assertEqual(["Frigate"], [item["name"] for item in self.shown()[f"here:{known}"]])
        # The source reports a new machine for that record (another serial): a new generation of its binding.
        now = self.clock()
        replacement = identity.binding_id("src-test", "vms", "1", 2)
        with self.store.transaction():
            self.store.connection.execute("UPDATE source_bindings SET inactive_at = ? WHERE id = ?", (now, self.nvr))
            identity._upsert(self.store, "source_bindings", {
                "id": replacement, "link_id": "src-test", "record_set": "vms", "native_key": "1", "generation": 2,
                "revision": "", "observation_id": "obs-test1", "system_id": None, "decision": None, "reason": "",
                "first_seen_at": now, "inactive_at": None, "updated_at": now})
            identity._upsert(self.store, "identifiers", {
                "id": identity.identifier_id(replacement, "name", "nvr01", ""), "binding_id": replacement,
                "type": "name", "value": "nvr01", "carried": "", "part": "", "first_seen_at": now,
                "suspended_at": None, "gone_at": None, "updated_at": now})
        self.assertEqual(known, resolve.work(self.store).machine(replacement).id)   # the same known system
        self.assertNotIn(f"on:{self.frigate}", self.shown())
        [candidate] = self.found()   # asked again, about the new machine
        self.assertEqual(replacement, candidate["machine"]["side"])

    def test_a_machine_attached_to_a_known_system_later_keeps_what_was_checked(self) -> None:
        self.settle_first()
        known = self.system("nvr01", "server", aliases=("198.51.100.38",))
        self.assertEqual([], self.found())   # not asked again under its new id
        self.assertEqual(["Frigate"], [item["name"] for item in self.shown()[f"here:{known}"]])

    def test_does_not_run_on_hides_it_from_the_machines_notes_and_a_hypervisor_never_hosts_its_vms_software(self):
        from knowitall2.app import assets

        known = self.system("nvr01", "server", aliases=("198.51.100.38",))
        resolve.forget_cached()
        self.assertEqual(["Frigate"], [item["name"] for item in assets.record(self.store, known, {})["hosts"]])
        self.assertEqual([], assets.record(self.store, self.hypervisor, {})["hosts"])   # named second
        self.settle_first(choice="does_not_run_on", found="nvr01 runs no containers")
        resolve.forget_cached()
        page = assets.record(self.store, known, {})
        self.assertEqual(([], []), (page["hosts"], page["placed_here"]))

    def test_the_command_line_corrects_a_placement(self) -> None:
        from types import SimpleNamespace

        from knowitall2.sources import command

        class Kept:
            def __init__(self, store):
                self._store = store

            def __getattr__(self, name):
                return getattr(self._store, name)

            def close(self):
                pass

        self.settle_first()
        arguments = SimpleNamespace(source_action="not-runs-on", software=self.frigate, machine=self.nvr,
                                    reason="moved to another VM")
        with mock.patch.object(command.Store, "open", return_value=Kept(self.store)):
            self.assertEqual(0, command.run(arguments))
        self.assertNotIn(f"on:{self.frigate}", self.shown())
        [row] = placement.effective(self.store).values()
        self.assertEqual(("not_runs_on", "command line"), (row["kind"], row["by_whom"]))
        arguments.machine = self.system("Docker", "software")
        with mock.patch.object(command.Store, "open", return_value=Kept(self.store)):
            self.assertNotEqual(0, command.run(arguments))

    def test_a_correction_under_another_id_of_the_machine_replaces_the_check(self) -> None:
        known = self.system("nvr01", "server", aliases=("198.51.100.38",))   # attached: the page shows sys-...
        self.settle_first()   # stored against the record (sb-...)
        placement.say(self.store, "not_runs_on", self.frigate, known, by="you", reason="moved", now=self.clock())
        shown = self.shown()
        self.assertNotIn(f"on:{self.frigate}", shown)
        self.assertEqual([self.frigate], [item["id"] for item in shown[f"not:{known}"]])
        [row] = placement.effective(self.store).values()
        self.assertEqual((self.nvr, "not_runs_on"), (row["object"], row["kind"]))   # stored as the record

    def test_a_placement_said_by_the_known_systems_id_does_not_survive_replacement(self) -> None:
        known = self.system("nvr01", "server", aliases=("198.51.100.38",))
        placement.say(self.store, "runs_on", self.frigate, known, by="you", reason="saw it", now=self.clock())
        self.assertIn(f"on:{self.frigate}", self.shown())
        now = self.clock()
        replacement = identity.binding_id("src-test", "vms", "1", 2)
        with self.store.transaction():
            self.store.connection.execute("UPDATE source_bindings SET inactive_at = ? WHERE id = ?", (now, self.nvr))
            identity._upsert(self.store, "source_bindings", {
                "id": replacement, "link_id": "src-test", "record_set": "vms", "native_key": "1", "generation": 2,
                "revision": "", "observation_id": "obs-test1", "system_id": None, "decision": None, "reason": "",
                "first_seen_at": now, "inactive_at": None, "updated_at": now})
            identity._upsert(self.store, "identifiers", {
                "id": identity.identifier_id(replacement, "name", "nvr01", ""), "binding_id": replacement,
                "type": "name", "value": "nvr01", "carried": "", "part": "", "first_seen_at": now,
                "suspended_at": None, "gone_at": None, "updated_at": now})
        self.assertNotIn(f"on:{self.frigate}", self.shown())

    def test_every_view_agrees_after_a_refusal_and_a_hypervisor_never_hosts_its_vms_software(self) -> None:
        from knowitall2.app import assets

        host = self.system("host01", "server")
        self.fill(self.frigate, "nvr01 VM on host host01", [self.cited.id])   # nvr01 is only a source's record
        resolve.forget_cached()
        self.assertEqual([], assets.record(self.store, host, {})["hosts"])
        known = self.system("nvr01", "server", aliases=("198.51.100.38",))
        placement.say(self.store, "not_runs_on", self.frigate, known, by="you", reason="moved", now=self.clock())
        resolve.forget_cached()
        page = assets.record(self.store, self.frigate, {})
        [runs_on] = [row for panel in page["panels"] for row in panel["rows"] if row["key"] == "runs_on"]
        self.assertTrue(runs_on["refuted"])
        self.assertIn("does not run on nvr01", runs_on["value"])
        self.store.set_note(self.cited.id, headline="Where Frigate runs", system_id=self.frigate, facet="where",
                            written_by="catalog", now=self.clock())
        [row] = [row for row in assets.home(self.store)["rows"] if row["id"] == self.frigate]
        self.assertEqual("", row["runs_on"])
        self.assertEqual([], assets.record(self.store, known, {})["hosts"])

    def test_what_was_said_about_a_machine_only_memories_knew_is_checked_again_once_a_source_reports_it(self):
        for kind in ("runs_on", "not_runs_on"):
            with self.subTest(kind=kind):
                self.store.connection.execute("DELETE FROM assertions")
                self.store.connection.execute("DELETE FROM systems WHERE name = 'nvr02'")
                self.store.connection.execute("DELETE FROM identifiers WHERE value = 'nvr02'")
                self.store.connection.execute("DELETE FROM source_bindings WHERE native_key = '2'")
                self.frigate = self.system("Frigate", "software", aliases=("Frigate NVR",))
                memory = self.memory.remember(f"Frigate ({kind}) runs on the nvr02 VM.", source="observed",
                                              scope="global").record
                self.fill(self.frigate, "nvr02 VM", [memory.id])
                only_memories = self.system("nvr02", "server")
                placement.say(self.store, kind, self.frigate, only_memories, by="you", reason="saw it",
                              now=self.clock())
                self.assertEqual(kind == "runs_on", f"on:{self.frigate}" in self.shown())
                self.assertEqual([], self.found())
                record = self.add_machine("nvr02", "198.51.100.39", key="2")   # now a source reports it
                self.assertNotIn(f"on:{self.frigate}", self.shown())
                [candidate] = self.found()
                self.assertEqual(record, candidate["machine"]["side"])


if __name__ == "__main__":
    unittest.main()
