"""Live reads through another source's record (docs/live-reads-plan.md, 0.25.0): a known system confirmed as one
source's record is read in another source only when that source's record is proven the same machine. Synthetic
servers and names only: the repository is public."""

import unittest
from datetime import datetime, timezone
from unittest import mock

import _support  # noqa: F401  (puts src on the path)
import test_source_resolve as resolve_tests
from test_sources import add_system

from knowitall2 import sources
from knowitall2.memory import Memory
from knowitall2.sources import assertions, lookups, resolve, rights
from knowitall2.sources.http import SourceError


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ThroughAnotherSourceTests(unittest.TestCase):
    # The resolver tests' lab: LibreNMS and vCenter, the camera VM proven one machine by its MAC carrying its
    # address in both, the NVR VM matched by name only.
    tearDown = resolve_tests.ShadowTests.tearDown
    link_monitor = resolve_tests.ShadowTests.link_monitor
    link_vcenter = resolve_tests.ShadowTests.link_vcenter

    def setUp(self):
        resolve_tests.ShadowTests.setUp(self)
        self.monitor_link = self.link_monitor()
        self.vcenter_link = self.link_vcenter()
        memory = Memory(self.store, agent="codex")
        self.camera = add_system(self.store, memory, "camera-host", [("camera-host records the cameras.", "about")],
                                 kind="server")
        self.nvr = add_system(self.store, memory, "nvr-host", [("nvr-host keeps the recordings.", "about")],
                              kind="server")
        resolve.forget_cached()

    def binding(self, link, name):
        row = next(row for row in self.store.observations(origin=link["id"]) if row["name"] == name)
        return lookups._current_binding(self.store, row["id"], link["id"])["id"]

    def confirm(self, kind, first, second):
        assertions.say(self.store, kind, first, second, by="agent codex", reason="checked on the machine itself",
                       evidence=["synthetic"], now=now())
        resolve.forget_cached()

    def test_a_vm_confirmed_in_vcenter_is_read_in_librenms_when_proven_the_same_machine(self):
        with self.assertRaises(SourceError):   # nothing confirmed yet
            lookups.target(self.store, sources.link(self.monitor_link["id"]), system="camera-host")
        self.confirm("same_as", self.binding(self.vcenter_link, "camera-box"), self.camera)
        found = lookups.target(self.store, sources.link(self.monitor_link["id"]), system="camera-host")
        self.assertEqual(self.binding(self.monitor_link, "camera-box.example.net"), found["binding"])
        self.assertIn("confirmed as Lab vCenter's record camera-box and proven the same machine", found["how"])
        self.assertIn("MAC 00:50:56:00:00:38 carrying 192.0.2.38", found["how"])

    def test_a_machine_matched_only_by_name_is_not_read_through_it(self):
        self.confirm("same_as", self.binding(self.vcenter_link, "nvr-vm"), self.nvr)
        with self.assertRaises(SourceError) as refused:
            lookups.target(self.store, sources.link(self.monitor_link["id"]), system="nvr-host")
        self.assertIn("not confirmed", str(refused.exception))

    def test_anything_said_against_it_stops_it(self):
        vcenter_record = self.binding(self.vcenter_link, "camera-box")
        monitor_record = self.binding(self.monitor_link, "camera-box.example.net")
        self.confirm("same_as", vcenter_record, self.camera)
        self.confirm("not_same_as", monitor_record, self.camera)
        with self.assertRaises(SourceError):
            lookups.target(self.store, sources.link(self.monitor_link["id"]), system="camera-host")

    def test_a_record_confirmed_as_two_systems_is_not_used(self):
        vcenter_record = self.binding(self.vcenter_link, "camera-box")
        self.confirm("same_as", vcenter_record, self.camera)
        self.confirm("same_as", vcenter_record, self.nvr)
        with self.assertRaises(SourceError):
            lookups.target(self.store, sources.link(self.monitor_link["id"]), system="camera-host")

    def test_only_proof_both_records_report_themselves_counts(self):
        for proof in ("serial ABC123", "serial AB 12 CD", "SMBIOS UUID 4210-aa",
                      "MAC 00:50:56:00:00:38 carrying 192.0.2.38 in both sources"):
            self.assertTrue(lookups.direct_proof(proof), proof)
        for proof in ("MAC 00:50:56:00:00:38 seen at 192.0.2.38 by Lab Switch",   # a third source's sighting
                      "MAC 00:50:56:00:00:38 seen at 192.0.2.38 by Lab in both sources",   # a label cannot pass it
                      "serial ABC123 (from the last values read)",   # a part its poll could not read
                      "MAC 00:50:56:00:00:38 carrying 192.0.2.38 in both sources (from the last values read)",
                      "same name camera-box", ""):
            self.assertFalse(lookups.direct_proof(proof), proof)

    def test_a_proof_that_is_not_direct_gives_no_read(self):
        self.confirm("same_as", self.binding(self.vcenter_link, "camera-box"), self.camera)
        with mock.patch.object(lookups, "direct_proof", return_value=False):
            with self.assertRaises(SourceError):
                lookups.target(self.store, sources.link(self.monitor_link["id"]), system="camera-host")

    def test_a_read_stops_when_how_its_record_is_known_changes(self):
        self.confirm("same_as", self.binding(self.vcenter_link, "camera-box"), self.camera)
        item = sources.link(self.monitor_link["id"])
        found = lookups.target(self.store, item, system="camera-host")
        declaration = {"kind": "outages"}
        basis = {"bound": "b", "account": "a", "record": None, "system": "camera-host", "name": None,
                 "record_set": None, "digest": lookups.digest(declaration), "user": None, "rev": None}
        steady = {"runs": True, "account": "a", "why": ""}
        with mock.patch.object(lookups, "policy", return_value=steady), \
                mock.patch.object(lookups, "declared", return_value={"outages": declaration}), \
                mock.patch.object(rights, "bound", return_value="b"), \
                mock.patch.object(rights, "current", return_value={"user": None}):
            self.assertIsNone(lookups._still(self.store, item["id"], "outages", found, basis))   # as it began
            with mock.patch.object(lookups, "_through_another",
                                   return_value=(found["binding"], "confirmed another way")):
                why = lookups._still(self.store, item["id"], "outages", found, basis)
        self.assertEqual("how camera-box.example.net is known changed", why)


if __name__ == "__main__":
    unittest.main()
