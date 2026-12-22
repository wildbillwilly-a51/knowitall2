"""Notes that a machine is normally off (docs/live-reads-plan.md, 0.26.0): context beside a live answer that never
changes it, dated from when it was recorded, about one record as it is now. Synthetic servers and names only: the
repository is public."""

import unittest
from datetime import datetime, timezone
from unittest import mock

import _support  # noqa: F401  (puts src on the path)
import test_source_lookups as lookup_tests
import test_source_resolve as resolve_tests

from knowitall2 import sources
from knowitall2.remote import RemoteError
from knowitall2.sources import expected, lookups, resolve
from knowitall2.sources.http import SourceError

EVIDENCE = "The owner wrote in the lab notes that it is a spare, powered on only for tests."


def at(epoch):
    return lambda: datetime.fromtimestamp(epoch, timezone.utc)


class NotedOutagesTests(unittest.TestCase):
    """A LibreNMS device with outages 26 hours ago (30 minutes) and 61 hours ago (2 hours), read on the server."""

    setUp = lookup_tests.LiveReadTests.setUp
    ask = lookup_tests.LiveReadTests.ask
    binding = lookup_tests.LiveReadTests.binding

    def note(self, **more):
        request = {"action": "expect", "link": "LibreNMS", "record": "vault-node",
                   "reason": "A spare, powered on only for tests.", "evidence": EVIDENCE, **more}
        return expected.apply(self.store, request, by="agent codex", owner=False)

    def test_a_note_adds_context_and_changes_nothing_the_source_reported(self):
        before = self.ask(record="vault-node", days=7)
        self.assertNotIn("expected", before)
        recent = self.fake.outages["1"][0]
        # Noted 48 hours ago: after the older outage ended, before the recent one began.
        found = lookups.target(self.store, sources.link(self.link), record="vault-node")
        note = expected.add(self.store, sources.link(self.link), found, value="normally_off",
                            reason="A spare, powered on only for tests.", evidence=EVIDENCE, by="agent codex",
                            clock=at(recent["going_down"] - 22 * 3600))
        after = self.ask(record="vault-node", days=7)
        for key in ("outages", "count", "shown", "minutes_down_in_window", "still_down", "meaning"):
            self.assertEqual(before["data"][key], after["data"][key], key)   # exactly as the source reported it
        said = after["expected"]
        self.assertEqual(("normally off", "agent codex", "an agent", "this record"),
                         tuple(said["notes"][0][key] for key in ("state", "by", "entered_by", "about")))
        self.assertEqual(30.0, said["minutes_down_while_noted"])   # the recent outage only: never the time before
        self.assertEqual([30.0], [entry["minutes_while_noted"] for entry in said["outages_while_noted"]])
        self.assertEqual(2, after["data"]["count"])   # the older outage, before the note, is listed all the same
        self.assertIn("hides nothing", said["meaning"])
        # Withdrawn ten minutes into the recent outage: only those ten minutes fell under it, and its dates stay.
        expected.withdraw(note["id"], by="agent codex", reason="It is in use again.",
                          clock=at(recent["going_down"] + 600))
        later = self.ask(record="vault-node", days=7)
        self.assertEqual(10.0, later["expected"]["minutes_down_while_noted"])
        self.assertIsNotNone(later["expected"]["notes"][0]["until"])
        self.assertEqual(before["data"]["minutes_down_in_window"], later["data"]["minutes_down_in_window"])
        # A window wholly after the withdrawal shows no note at all.
        self.assertNotIn("expected", self.ask(record="vault-node", days=1))

    def test_who_may_add_and_withdraw(self):
        with self.assertRaises(SourceError) as refused:   # an agent gives its evidence
            self.note(evidence="")
        self.assertIn("evidence", str(refused.exception))
        with self.assertRaises(SourceError):
            self.note(reason="off")
        with self.assertRaises(SourceError):
            self.note(state="decommissioned")
        with self.assertRaises(SourceError):   # nothing is noted about a name that is not certain
            self.note(record="", name="nobody-knows-this")
        first = self.note()["recorded"]
        with self.assertRaises(SourceError) as twice:
            self.note()
        self.assertIn(first["note"], str(twice.exception))
        expected.apply(self.store, {"action": "unexpect", "note": first["note"], "reason": "In use again."},
                       by="agent other", owner=False)   # any agent withdraws an agent's note
        with self.assertRaises(SourceError):
            expected.withdraw(first["note"], by="agent other")   # once
        owners = expected.apply(self.store, {"action": "expect", "link": "LibreNMS", "name": "vault-node",
                                             "reason": "My spare box for tests."},
                                by="keeper (server page)", owner=True)["recorded"]   # the owner needs no evidence
        self.assertEqual("the owner", owners["entered_by"])
        with self.assertRaises(SourceError) as theirs:
            expected.withdraw(owners["note"], by="agent codex")
        self.assertIn("only the owner", str(theirs.exception))
        expected.withdraw(owners["note"], by="keeper (server page)", owner=True)
        shown = expected.for_link(self.link)
        self.assertEqual(2, len(shown))
        self.assertTrue(all(note["until"] for note in shown))   # nothing is deleted

    def test_a_replaced_machine_under_the_same_name_starts_without_the_note(self):
        self.note()
        binding = self.binding("vault-node")
        self.assertEqual(1, len(expected.for_record(self.store, binding["id"])))
        # The next generation of the same record is another binding: the note stays with what it was about.
        self.assertEqual([], expected.for_record(self.store, binding["id"].replace(binding["id"][-4:], "0000")))
        self.store.connection.execute("UPDATE source_bindings SET inactive_at = ? WHERE id = ?",
                                      ("2026-12-22T00:00:00Z", binding["id"]))
        self.assertEqual([], expected.in_effect(self.store))   # and recall no longer shows it for that record

    def test_notes_that_cannot_be_read_are_said_to_be_so_and_cost_no_answer(self):
        self.note()
        (sources.folder() / expected.FILE).write_text("{not json", encoding="utf-8")
        found = self.ask(record="vault-node", days=7)
        self.assertEqual(2, found["data"]["count"])
        self.assertIn("damaged", found["expected"]["unavailable"])
        with self.assertRaises(SourceError):   # and nothing is written over a file that cannot be read
            self.note()
        self.assertEqual("{not json", (sources.folder() / expected.FILE).read_text(encoding="utf-8"))

    def test_a_file_that_is_not_text_or_not_notes_is_damaged_too(self):
        self.note()
        path = sources.folder() / expected.FILE
        for damage in (b"\xff\xfe\x00garbage", b'[{"id": "ex-1"}]', b'{"id": "ex-1"}',
                       b'[{"id": "ex-1", "link": "l", "binding": "b", "at": "2026-12-01T00:00:00Z", "also": 7}]'):
            with self.subTest(damage):
                path.write_bytes(damage)
                with self.assertRaises(SourceError):
                    expected.notes()
                self.assertEqual([], sources.overview()[0]["expected"])
                self.assertIn("damaged", sources.overview()[0]["expected_error"])   # the page says so
                found = self.ask(record="vault-node", days=7)
                self.assertIn("damaged", found["expected"]["unavailable"])
                lookups._hint_cache.clear()
                answer = self.memory.recall("vault-node")
                self.assertIn("What can be asked of them live now", answer)   # the questions are still offered
                self.assertNotIn("What was noted about them", answer)
                self.assertEqual(damage, path.read_bytes())

    def test_minutes_while_noted_count_overlapping_and_ongoing_outages_once(self):
        now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
        hour = 3600
        base = int(now.timestamp())
        found = lookups.target(self.store, sources.link(self.link), record="vault-node")
        expected.add(self.store, sources.link(self.link), found, value="normally_off",
                     reason="A spare, powered on only for tests.", evidence=EVIDENCE, by="agent codex",
                     clock=at(base - 5 * hour))
        # Two outages that overlap each other (8 h to 6 h ago, and 7 h to 4 h ago), and one still going (from 1 h ago).
        intervals = [(base - 8 * hour, base - 6 * hour), (base - 7 * hour, base - 4 * hour), (base - hour, None)]
        start = datetime.fromtimestamp(base - 24 * hour, timezone.utc)
        data = lookups.outages(intervals, start, now, now)
        said = expected.context(self.store, found["binding"], now=now, start=start, end=now, intervals=intervals,
                                outages=data["outages"])
        self.assertEqual(300.0, data["minutes_down_in_window"])   # 8 h to 4 h ago once, and the last hour
        self.assertEqual(120.0, said["minutes_down_while_noted"])   # 5 h to 4 h ago, and the last hour
        self.assertEqual({60.0}, {entry["minutes_while_noted"] for entry in said["outages_while_noted"]})
        self.assertEqual(2, len(said["outages_while_noted"]))   # the outage that ended before the note is not there
        self.assertLessEqual(said["minutes_down_while_noted"], data["minutes_down_in_window"])

    def test_recall_shows_a_note_in_effect_with_who_gave_it_until_it_is_withdrawn(self):
        made = self.note()["recorded"]
        answer = self.memory.recall("vault-node")
        self.assertIn("What was noted about them", answer)
        self.assertIn("normally off since", answer)
        self.assertIn("agent codex (an agent)", answer)
        self.assertIn("As of the last few minutes", answer)
        expected.withdraw(made["note"], by="agent codex")   # seen at once where the notes live
        self.assertNotIn("What was noted about them", self.memory.recall("vault-node"))


class NotedThroughAnotherSourceTests(unittest.TestCase):
    """The resolver tests' lab: the camera VM proven one machine in vCenter and LibreNMS, the NVR VM matched by name
    only."""

    tearDown = resolve_tests.ShadowTests.tearDown
    link_monitor = resolve_tests.ShadowTests.link_monitor
    link_vcenter = resolve_tests.ShadowTests.link_vcenter

    def setUp(self):
        resolve_tests.ShadowTests.setUp(self)
        self.monitor_link = self.link_monitor()
        self.vcenter_link = self.link_vcenter()
        resolve.forget_cached()
        serving = mock.patch.object(sources, "serves_reads", lambda store: True)   # as on the server
        serving.start()
        self.addCleanup(serving.stop)

    def binding(self, link, name):
        row = next(row for row in self.store.observations(origin=link["id"]) if row["name"] == name)
        return lookups._current_binding(self.store, row["id"], link["id"])["id"]

    def note(self, record):
        return expected.apply(self.store, {"action": "expect", "link": self.vcenter_link["id"], "record": record,
                                           "reason": "A spare, powered on only for tests.", "evidence": EVIDENCE},
                              by="agent codex", owner=False)

    def test_a_note_follows_only_a_record_proven_the_same_machine_then_and_now(self):
        made = self.note("camera-box")
        self.assertEqual(["Lab LibreNMS's record camera-box.example.net"], made["also_shown_for"])
        monitor_record = self.binding(self.monitor_link, "camera-box.example.net")
        [(note, about)] = expected.for_record(self.store, monitor_record)
        self.assertIn("Lab vCenter's record camera-box, proven the same machine (MAC 00:50:56:00:00:38", about)
        self.assertEqual(2, len(expected.in_effect(self.store)))   # recall: both records
        # The proof no longer holds (a poll could not read it, the link went stale): the note is not shown there.
        with mock.patch.object(expected, "_proven_with", lambda store, binding: []):
            self.assertEqual([], expected.for_record(self.store, monitor_record))
            self.assertEqual(1, len(expected.in_effect(self.store)))
        # Each condition of the proof itself: both links polled recently, and proof both records report themselves.
        with mock.patch.object(lookups, "resolve_fresh", lambda resolution, link: link != self.monitor_link["id"]):
            self.assertEqual([], expected.for_record(self.store, monitor_record))
        with mock.patch.object(lookups, "direct_proof", lambda reason: False):
            self.assertEqual([], expected.for_record(self.store, monitor_record))
        self.assertEqual(1, len(expected.for_record(self.store, monitor_record)))
        # A machine matched by name only never shares a note.
        named = self.note("nvr-vm")
        self.assertEqual([], named["also_shown_for"])
        self.assertEqual([], expected.for_record(self.store, self.binding(self.monitor_link, "nvr-vm.example.net")))

    def test_a_record_joined_after_the_note_was_made_does_not_inherit_it(self):
        with mock.patch.object(expected, "_proven_with", lambda store, binding: []):   # not proven when noted
            self.note("camera-box")
        self.assertEqual([], expected.for_record(self.store,
                                                 self.binding(self.monitor_link, "camera-box.example.net")))


class ServerRouteTests(unittest.TestCase):
    setUp = lookup_tests.ServerRouteTests.setUp

    def test_a_connected_agent_notes_and_withdraws_with_its_own_key(self):
        # Who gave a note comes from the key it was sent with, never from what the request says.
        made = self.client.expect({"action": "expect", "link": "LibreNMS", "name": "vault-node",
                                   "reason": "A spare, powered on only for tests.", "evidence": EVIDENCE,
                                   "owner": True, "by": "keeper (server page)"})
        self.assertEqual(("codex on laptop", "an agent"), (made["recorded"]["by"], made["recorded"]["entered_by"]))
        offered = self.client.offered()
        self.assertEqual(["normally off"], [entry["state"] for entry in offered["expected"]])
        found = self.client.read({"link": "LibreNMS", "lookup": "outages", "record": "vault-node", "days": 7})
        self.assertEqual("codex on laptop", found["expected"]["notes"][0]["by"])
        with self.assertRaises(RemoteError) as refused:
            self.client.expect({"action": "expect", "link": "LibreNMS", "name": "vault-node",
                                "reason": "A spare, powered on only for tests."})
        self.assertEqual(409, refused.exception.status)
        gone = self.client.expect({"action": "unexpect", "note": made["recorded"]["note"], "reason": "In use."})
        self.assertIsNotNone(gone["withdrawn"]["until"])
        self.assertEqual([], self.client.offered()["expected"])


if __name__ == "__main__":
    unittest.main()
